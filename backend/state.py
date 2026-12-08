"""Thread-safe state snapshots and subscription delivery."""
import asyncio
import threading
import time


def now_ms():
    return time.time_ns() // 1_000_000


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.current = self._snapshot("idle")
        self.listeners = {}

    @staticmethod
    def _snapshot(status, **fields):
        return {
            "status": status, "level": 0.0, "duration_ms": 0, "text": "", "raw_text": "",
            "corrections_applied": [], "error_code": None, "error_message": None,
            "source": None, "timestamp": now_ms(), **fields,
        }

    def snapshot(self):
        with self.lock:
            return self.current

    def publish(self, status, *, only_if=None, **fields):
        with self.lock:
            if only_if is not None and self.current["status"] != only_if:
                return
            self.current = self._snapshot(status, **fields)
            for queue, loop in self.listeners.items():
                loop.call_soon_threadsafe(self._enqueue, queue, self.current)

    @staticmethod
    def _enqueue(queue, snapshot):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(snapshot)

    async def events(self, heartbeat=15):
        queue = asyncio.Queue(maxsize=128)
        loop = asyncio.get_running_loop()
        with self.lock:
            self.listeners[queue] = loop
            initial = self.current
        try:
            yield initial
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), heartbeat)
                except TimeoutError:
                    yield None
        finally:
            with self.lock:
                self.listeners.pop(queue)
