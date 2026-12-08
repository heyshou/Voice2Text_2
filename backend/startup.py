"""Manage the current Windows user's Voice2Text Run entry."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from subprocess import list2cmdline
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "Voice2Text_2"


class StartupError(OSError):
    pass


def startup_command(root: Path) -> str:
    executable = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        executable = executable.resolve()
        command = [str(executable)]
        default_root = executable.parent
    else:
        default_root = Path(__file__).resolve().parents[1]
        pythonw = executable.with_name("pythonw.exe")
        if not pythonw.is_file():
            raise StartupError("找不到 pythonw.exe，无法设置无控制台开机启动。")
        command = [str(pythonw), str(default_root / "backend/app.py")]
    if root.resolve() != default_root:
        command.extend(["--root", str(root.resolve())])
    result = list2cmdline(command)
    if len(result.encode("utf-16-le")) > 260 * 2:
        raise StartupError("开机启动命令超过 Windows 的长度限制，请将应用放在更短的路径。")
    return result


@contextmanager
def launch_on_startup(enabled: bool, root: Path):
    """Apply the Run value, restoring it if saving the settings fails."""
    if sys.platform != "win32":
        if enabled:
            raise StartupError("开机启动仅支持 Windows。")
        yield
        return

    import winreg

    def apply(key, name, value):
        if value is None:
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass
        else:
            command, kind = value
            winreg.SetValueEx(key, name, 0, kind, command)

    def read(key, name):
        try:
            return winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            return None

    desired = (startup_command(root), winreg.REG_SZ) if enabled else None
    access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
    with ExitStack() as stack:
        changed = []

        def restore():
            for name, previous, value in reversed(changed):
                if read(key, name) == value:
                    apply(key, name, previous)

        try:
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access)
            except FileNotFoundError:
                key = None
                if enabled:
                    key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access)
            if key is not None:
                stack.enter_context(key)
                previous = read(key, RUN_VALUE)
                if previous != desired:
                    apply(key, RUN_VALUE, desired)
                    changed.append((RUN_VALUE, previous, desired))
        except OSError as exc:
            try:
                restore()
            except OSError as restore_error:
                raise StartupError("无法恢复 Windows 开机启动项。") from restore_error
            raise StartupError("无法更新当前用户的 Windows 开机启动项。") from exc

        try:
            yield
        except BaseException:
            try:
                restore()
            except OSError as exc:
                raise StartupError("设置保存失败，且无法恢复 Windows 开机启动项。") from exc
            raise
