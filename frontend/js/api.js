/**
 * Voice2Text Frontend API & Mock Adapter (Classic Script, Zero-Build)
 * 100% aligned with Docs/Specs/Voice2Orca_Architecture_and_API_Contract.md
 * Exposes window.Voice2OrcaAPI (and alias window.Voice2TextAPI) so file:// and http://127.0.0.1:<port> both work with zero CORS issues.
 */
(function (global) {
  'use strict';

  const DEFAULT_API_BASE = 'http://127.0.0.1:17890';
  // Aligned with backend/glossary.py: Unicode word chars excluding Han so English words may touch Chinese prose.
  const HAN_CHARS = '\\u3400-\\u9fff\\uf900-\\ufaff\\u{20000}-\\u{323af}';
  const HAN_CLASS = `[${HAN_CHARS}]`;
  const HAN_CHAR_RE = new RegExp(`^${HAN_CLASS}$`, 'u');
  const UNICODE_WORD_CLASS = '[\\p{L}\\p{N}_]';
  const UNICODE_WORD_CHAR_RE = /^[\p{L}\p{N}_]$/u;

  function getUrlParams() {
    const search = (global.location && global.location.search) || '';
    return new URLSearchParams(search);
  }

  /**
   * Strictly validate loopback-only HTTP origins: http://127.0.0.1:* or http://localhost:*
   * Rejects any external host, non-http scheme, or malformed URL.
   */
  function normalizeLoopbackOrigin(rawUrl) {
    if (typeof rawUrl !== 'string' || !rawUrl.trim()) return null;
    try {
      const parsed = new URL(rawUrl.trim());
      const isLoopbackHost =
        parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost';
      if (parsed.protocol !== 'http:' || !isLoopbackHost) {
        return null;
      }
      return parsed.origin;
    } catch {
      return null;
    }
  }

  function getApiBase() {
    const params = getUrlParams();
    const explicitApi = params.get('api');
    if (explicitApi) {
      const safeExplicit = normalizeLoopbackOrigin(explicitApi);
      if (safeExplicit) return safeExplicit;
      // Reject non-loopback ?api= overrides and fall through safely
    }

    const injectedApiBase =
      (typeof global.VOICE2TEXT_API_BASE === 'string' && global.VOICE2TEXT_API_BASE) ||
      (typeof global.VOICE2ORCA_API_BASE === 'string' && global.VOICE2ORCA_API_BASE);
    if (injectedApiBase) {
      const safeInjected = normalizeLoopbackOrigin(injectedApiBase);
      if (safeInjected) return safeInjected;
    }

    // Prefer same-origin loopback HTTP (e.g. backend hosted on alternate VOICE2TEXT_PORT / VOICE2ORCA_PORT)
    if (global.location && global.location.origin) {
      const sameOriginLoopback = normalizeLoopbackOrigin(global.location.origin);
      if (sameOriginLoopback) return sameOriginLoopback;
    }

    return DEFAULT_API_BASE;
  }

  function isExplicitMock() {
    const params = getUrlParams();
    return params.get('mock') === '1' || params.get('mock') === 'true';
  }

  /**
   * Returns true only when the page itself is served from the same loopback HTTP origin
   * as the Voice2Text backend (matches backend/server.py same-origin check for launch_on_startup).
   */
  function isSameOriginHosted() {
    if (!global.location || !global.location.origin) return false;
    const pageOrigin = normalizeLoopbackOrigin(global.location.origin);
    if (!pageOrigin) return false;
    return pageOrigin === getApiBase();
  }

  /* --------------------------------------------------------------------------
     Mock Store (seeded from config/glossary.yaml structure)
     -------------------------------------------------------------------------- */
  const mockStore = {
    windowMode: 'compact',
    state: {
      status: 'idle',
      level: 0,
      duration_ms: 0,
      text: '',
      raw_text: '',
      corrections_applied: [],
      source: null,
      error_code: null,
      error_message: null,
      timestamp: Date.now(),
    },
    glossary: {
      hotwords: [
        'Orca', 'Codex', 'Antigravity', 'Gemini', 'Unity',
        'UWB', 'LD600', 'LD600-I', 'Anchor', 'pywebview',
        'worktree', 'git diff', 'Spec', 'Stage 1', 'Stage 2',
        'Reviewer', 'Design Tokens',
      ],
      replacements: [
        { wrong: ['奥卡', '欧卡', '偶卡', '喔卡'], right: 'Orca', case_insensitive: true },
        { wrong: ['科德克斯', '考德克斯', '抠德克斯', 'codex'], right: 'Codex', case_insensitive: true },
        { wrong: ['反重力', '安提格拉维蒂', 'antigravity'], right: 'Antigravity', case_insensitive: true },
        { wrong: ['优大步留比', '优W比', 'u w b', 'uwb'], right: 'UWB', case_insensitive: true },
        { wrong: ['LD 600', 'ld600', '老弟600'], right: 'LD600', case_insensitive: true },
        { wrong: ['锚点Anchor', '安克', 'anchor'], right: 'Anchor', case_insensitive: false },
        { wrong: ['工作树', 'work tree'], right: 'worktree', case_insensitive: true },
        { wrong: ['git 迪夫', 'get diff'], right: 'git diff', case_insensitive: true },
      ],
    },
    settings: {
      hotkey: 'right_alt',
      hotkey_mode: 'hold',
      stt_engine: 'paraformer_zh',
      model_size: 'int8',
      model_ready: true,
      device: 'cpu',
      input_device: null,
      mic_warm_standby: true,
      launch_on_startup: false,
      auto_enter: false,
      always_on_top: true,
      overlay_position: 'bottom_center',
      streaming_paste: true,
      cloud_enabled: false,
      cloud_mode: 'llm_polish',
      cloud_api_base: '',
      cloud_api_key: '',
      cloud_model: '',
    },
    devices: {
      default_id: null,
      devices: [
        { id: '0', name: '麦克风阵列 (Realtek Audio)', is_default: true, sample_rate: 16000 },
        { id: '1', name: 'USB 桌面会议麦克风 (UAC 2.0)', is_default: false, sample_rate: 48000 },
      ],
    },
    runtime: {
      punct_ready: true,
    },
    models: [
      {
        engine: 'paraformer_zh',
        name: 'Paraformer-zh + CT-Transformer 离线标点',
        ready: true,
        punct_ready: true,
        approx_size_label: '~280 MB',
        approx_bytes: 294000000,
        preferred_device: 'cpu',
        effective_device: 'cpu',
      },
    ],
    download: {
      status: 'idle',
      engine: null,
      downloaded_bytes: 0,
      total_bytes: 0,
      percent: 0.0,
      speed_bps: 0.0,
      current_file: '',
      error: null,
    },
    history: [
      {
        id: 'hist-001',
        timestamp: Date.now() - 1000 * 60 * 3,
        raw_text: '帮我用奥卡叫科德克斯查一下优大步留比和老弟600的定位参数',
        text: '帮我用Orca叫Codex查一下UWB和LD600的定位参数',
        corrections_applied: [
          { from: '奥卡', to: 'Orca' },
          { from: '科德克斯', to: 'Codex' },
          { from: '优大步留比', to: 'UWB' },
          { from: '老弟600', to: 'LD600' },
        ],
        duration_ms: 3420,
        source: 'offline_paraformer',
      },
      {
        id: 'hist-002',
        timestamp: Date.now() - 1000 * 60 * 18,
        raw_text: '在工作树里跑一下 git 迪夫，确认没有动到后端接口契约',
        text: '在worktree里跑一下 git diff，确认没有动到后端接口契约',
        corrections_applied: [
          { from: '工作树', to: 'worktree' },
          { from: 'git 迪夫', to: 'git diff' },
        ],
        duration_ms: 2680,
        source: 'cloud_polish',
      },
      {
        id: 'hist-003',
        timestamp: Date.now() - 1000 * 60 * 52,
        raw_text: '请把反重力里面的测试日志发给审查官复核一下',
        text: '请把Antigravity里面的测试日志发给审查官复核一下',
        corrections_applied: [
          { from: '反重力', to: 'Antigravity' },
        ],
        duration_ms: 2150,
        source: 'fallback_offline',
      },
      {
        id: 'hist-004',
        timestamp: Date.now() - 1000 * 60 * 125,
        raw_text: '今天先完成第一阶段的前端交互验收，所有文字只上屏不自动回车',
        text: '今天先完成第一阶段的前端交互验收，所有文字只上屏不自动回车',
        corrections_applied: [],
        duration_ms: 3100,
        source: null,
      },
    ],
  };

  function delay(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function escapeRegExp(str) {
    return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function needsBoundary(char) {
    return Boolean(char) && UNICODE_WORD_CHAR_RE.test(char) && !HAN_CHAR_RE.test(char);
  }

  /**
   * 1:1 aligned with backend/glossary.py literal_pattern():
   * Fixed-width lookbehind/lookahead on Unicode word chars vs Han characters.
   */
  function buildTermPattern(word) {
    const chars = Array.from(word);
    const left = needsBoundary(chars[0])
      ? `(?:(?<!${UNICODE_WORD_CLASS})|(?<=${HAN_CLASS}))`
      : '';
    const right = needsBoundary(chars[chars.length - 1])
      ? `(?:(?!${UNICODE_WORD_CLASS})|(?=${HAN_CLASS}))`
      : '';
    return `${left}${escapeRegExp(word)}${right}`;
  }

  /**
   * 1:1 aligned with backend/glossary.py correct():
   * Tracks protected spans and searches against the complete current text
   * so boundaries see prior replacements (e.g. "écodex" -> "écodex",
   * "codexcli" -> "codexcli", "奥卡codex" -> "Orcacodex").
   */
  function runMockGlossaryTest(rawText) {
    const inputText = String(rawText || '');
    const applied = [];
    let spans = [[inputText, false]];

    for (const rule of mockStore.glossary.replacements) {
      if (!rule || !Array.isArray(rule.wrong) || !rule.right) continue;
      const terms = rule.wrong
        .map((w) => String(w || '').trim())
        .filter(Boolean)
        .sort((a, b) => b.length - a.length);
      if (terms.length === 0) continue;

      const flags = rule.case_insensitive ? 'giu' : 'gu';
      const pattern = new RegExp(terms.map(buildTermPattern).join('|'), flags);

      const nextSpans = [];
      let position = 0;
      const current = spans.map(([part]) => part).join('');

      for (const [part, isProtected] of spans) {
        const end = position + part.length;
        let cursor = position;
        if (!isProtected) {
          pattern.lastIndex = position;
          let match;
          while ((match = pattern.exec(current)) !== null) {
            const matchStart = match.index;
            const matchEnd = matchStart + match[0].length;
            if (matchStart >= end || matchEnd > end) {
              break;
            }
            const original = match[0];
            if (matchStart > cursor) {
              nextSpans.push([current.slice(cursor, matchStart), false]);
            }
            nextSpans.push([rule.right, true]);
            if (original !== rule.right) {
              applied.push({ from: original, to: rule.right });
            }
            cursor = matchEnd;
            if (match[0].length === 0) {
              pattern.lastIndex += 1;
            }
          }
        }
        if (end > cursor) {
          nextSpans.push([current.slice(cursor, end), isProtected]);
        }
        position = end;
      }

      spans = nextSpans.filter(([part]) => part.length > 0);
    }

    return {
      raw_text: inputText,
      corrected_text: spans.map(([part]) => part).join(''),
      corrections_applied: applied,
    };
  }

  function clone(data) {
    return JSON.parse(JSON.stringify(data));
  }

  /* --------------------------------------------------------------------------
     Runtime Mode Detection
     -------------------------------------------------------------------------- */
  let runtimeMockMode = isExplicitMock();
  let backendChecked = runtimeMockMode;
  const modeListeners = new Set();

  function isMockMode() {
    return runtimeMockMode;
  }

  function onModeChange(fn) {
    modeListeners.add(fn);
    return () => modeListeners.delete(fn);
  }

  function setMockMode(flag) {
    if (runtimeMockMode !== flag) {
      runtimeMockMode = flag;
      modeListeners.forEach((fn) => fn(flag));
    }
  }

  async function fetchWithTimeout(url, options = {}, timeoutMs = 2500) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options, signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  async function probeBackend() {
    if (isExplicitMock()) {
      setMockMode(true);
      backendChecked = true;
      return false;
    }
    try {
      const res = await fetchWithTimeout(`${getApiBase()}/api/state`, { method: 'GET' }, 1500);
      if (res.ok) {
        setMockMode(false);
        backendChecked = true;
        return true;
      }
    } catch {
      // Backend unavailable -> automatically fall back to mock mode per Spec
    }
    setMockMode(true);
    backendChecked = true;
    return false;
  }

  async function requestJson(path, options = {}, timeoutMs = 5000) {
    if (!backendChecked) {
      await probeBackend();
    }
    if (runtimeMockMode) {
      return null;
    }
    const res = await fetchWithTimeout(`${getApiBase()}${path}`, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    }, timeoutMs);

    if (!res.ok) {
      let errDetail = `HTTP ${res.status}`;
      try {
        const data = await res.json();
        if (data && (data.error_message || data.detail || data.message)) {
          errDetail = data.error_message || data.detail || data.message;
        }
      } catch {
        // ignore json parse error
      }
      throw new Error(errDetail);
    }
    return res.json();
  }

  /* --------------------------------------------------------------------------
     Contract Endpoints
     -------------------------------------------------------------------------- */
  async function getState() {
    const live = await requestJson('/api/state');
    if (live) return live;
    return clone(mockStore.state);
  }

  async function getGlossary() {
    const live = await requestJson('/api/glossary');
    if (live) return live;
    await delay(140);
    return clone(mockStore.glossary);
  }

  async function saveGlossary(payload) {
    const cleanPayload = {
      hotwords: Array.isArray(payload.hotwords) ? payload.hotwords : [],
      replacements: Array.isArray(payload.replacements) ? payload.replacements : [],
    };

    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/glossary', {
        method: 'PUT',
        body: JSON.stringify(cleanPayload),
      });
    }

    await delay(260);
    mockStore.glossary = clone(cleanPayload);
    return {
      ok: true,
      hotword_count: cleanPayload.hotwords.length,
      rule_count: cleanPayload.replacements.length,
    };
  }

  async function testGlossary(text) {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/glossary/test', {
        method: 'POST',
        body: JSON.stringify({ text }),
      });
    }

    await delay(180);
    return runMockGlossaryTest(text);
  }

  const WINDOW_MODE_DIMENSIONS = {
    compact: { width: 560, height: 132 },
    expanded: { width: 760, height: 600 },
  };

  let mockWindowSize = { ...WINDOW_MODE_DIMENSIONS.compact };

  async function setWindowMode(mode) {
    const normalized = mode === 'expanded' ? 'expanded' : 'compact';
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/window/mode', {
        method: 'POST',
        body: JSON.stringify({ mode: normalized }),
      });
    }

    await delay(60);
    mockStore.windowMode = normalized;
    const dims = WINDOW_MODE_DIMENSIONS[normalized];
    mockWindowSize = { width: dims.width, height: dims.height };
    return {
      mode: normalized,
      width: dims.width,
      height: dims.height,
    };
  }

  async function resizeWindow(height, width) {
    const payload = { height: Math.round(Number(height) || WINDOW_MODE_DIMENSIONS.compact.height) };
    if (width !== undefined && width !== null && Number.isFinite(Number(width))) {
      payload.width = Math.round(Number(width));
    }

    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/window/resize', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
    }

    const screenCap = Math.max(
      360,
      Math.floor(((global.screen && global.screen.availHeight) || 900) * 0.72),
    );
    const nextHeight = Math.max(108, Math.min(payload.height, screenCap));
    const nextWidth = payload.width ? Math.max(420, payload.width) : mockWindowSize.width;
    mockWindowSize = { width: nextWidth, height: nextHeight };
    return {
      width: nextWidth,
      height: nextHeight,
    };
  }

  const MOCK_EXTRACT_STOPWORDS = new Set([
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'your', 'have', 'will',
    'are', 'was', 'were', 'not', 'but', 'can', 'use', 'using', 'used', 'all', 'any', 'only',
    'true', 'false', 'null', 'none', 'http', 'https', 'www', 'com',
    '我们', '你们', '他们', '可以', '进行', '使用', '通过', '需要', '因为', '所以', '如果',
    '但是', '这个', '那个', '以及', '已经', '支持', '实现', '提供', '自动', '默认', '当前',
    '并且', '或者', '同时', '包含', '包括', '主要', '用于', '基于', '一个', '一种', '相关',
  ]);

  function runMockExtractTerms(rawText) {
    const text = String(rawText || '').trim();
    if (!text) {
      return { candidates: [], existing_skipped: [] };
    }

    const found = [];
    const seenKeys = new Set();
    const addCandidate = (raw) => {
      const cleaned = String(raw || '').trim().replace(/^[\s"'`“”‘’「」『』《》()（）\[\]【】.,;:!?，。；：！？]+|[\s"'`“”‘’「」『』《》()（）\[\]【】.,;:!?，。；：！？]+$/g, '');
      if (!cleaned || cleaned.length < 2 || cleaned.length > 32) return;
      if (/^\d+(?:\.\d+)?$/.test(cleaned)) return;
      const key = cleaned.toLowerCase();
      if (MOCK_EXTRACT_STOPWORDS.has(key) || seenKeys.has(key)) return;
      seenKeys.add(key);
      found.push(cleaned);
    };

    // 1. Quoted / book-title / backtick terms
    const quotedRe = /[「『《“`]([^」』》”`\r\n]{2,24})[」』》”`]/g;
    let m;
    while ((m = quotedRe.exec(text)) !== null) {
      const inner = m[1].trim();
      if (inner && !/[，。；：！？,;]/.test(inner)) {
        addCandidate(inner);
      }
    }

    // 2. Technical English / alphanumeric / hyphenated / CamelCase / acronym tokens
    const techRe = /\b(?:[A-Za-z]{1,}[0-9][A-Za-z0-9._-]*|[A-Za-z]+(?:[-_][A-Za-z0-9]+)+|[a-z]+[A-Z][A-Za-z0-9]*|[A-Z]{2,}[A-Za-z0-9]*|[A-Z][a-z]{3,})\b/g;
    while ((m = techRe.exec(text)) !== null) {
      addCandidate(m[0]);
    }

    // 3. Domain Chinese compound terms (technical suffixes, trimming leading function words)
    const zhDomainRe = /[\u4e00-\u9fff]{2,6}(?:滤波|算法|模型|引擎|词典|热词|协议|接口|架构|定位|识别|纠错|联想|推理|权重|参数|矩阵|向量|特征|模块|芯片|框架|系统|服务|缓存|索引|工作树|剪贴板|常驻窗|语音窗)/g;
    while ((m = zhDomainRe.exec(text)) !== null) {
      const trimmedZh = m[0].replace(/^(?:在最新|在|基于|使用|支持|通过|进行|采用|提供|实现|当前|离线|本地|的|与|和|及)+/, '');
      if (trimmedZh.length >= 3 && trimmedZh.length <= 8) {
        addCandidate(trimmedZh);
      }
    }

    // 4. Repeated Chinese 2-5 char terms inside short segments
    const zhCounts = new Map();
    const zhSegRe = /[\u4e00-\u9fff]{2,5}/g;
    while ((m = zhSegRe.exec(text)) !== null) {
      const token = m[0];
      if (!MOCK_EXTRACT_STOPWORDS.has(token)) {
        zhCounts.set(token, (zhCounts.get(token) || 0) + 1);
      }
    }
    for (const [term, count] of zhCounts.entries()) {
      if (count >= 2) {
        addCandidate(term);
      }
    }

    const existingLower = new Set(
      (mockStore.glossary.hotwords || []).map((w) => String(w || '').trim().toLowerCase()),
    );
    const candidates = [];
    const existingSkipped = [];
    for (const term of found) {
      if (existingLower.has(term.toLowerCase())) {
        existingSkipped.push(term);
      } else if (candidates.length < 40) {
        candidates.push(term);
      }
    }

    return {
      candidates,
      existing_skipped: existingSkipped,
    };
  }

  async function extractGlossaryTerms(text) {
    const content = String(text || '');
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/glossary/extract', {
        method: 'POST',
        body: JSON.stringify({ text: content }),
      });
    }

    await delay(180);
    return runMockExtractTerms(content);
  }

  /* --------------------------------------------------------------------------
     V7 Hotkey Free-Record Capture (POST /api/hotkey/capture)
     -------------------------------------------------------------------------- */
  const HOTKEY_LABELS = {
    right_alt: '右 Alt 键',
    left_alt: '左 Alt 键',
    right_ctrl: '右 Ctrl 键',
    left_ctrl: '左 Ctrl 键',
    right_shift: '右 Shift 键',
    left_shift: '左 Shift 键',
    caps_lock: 'CapsLock 键',
    tab: 'Tab 键',
    backquote: '反引号键 (`)',
    insert: 'Insert 键',
    delete: 'Delete 键',
    home: 'Home 键',
    end: 'End 键',
    page_up: 'PageUp 键',
    page_down: 'PageDown 键',
    pause: 'Pause 键',
    scroll_lock: 'ScrollLock 键',
    mouse_middle: '鼠标中键 (Middle)',
    mouse_x1: '鼠标侧键 1 (XButton1)',
    mouse_x2: '鼠标侧键 2 (XButton2)',
  };
  const HOTKEY_MODIFIERS = ['left_ctrl', 'right_ctrl', 'left_alt', 'right_alt', 'left_shift', 'right_shift'];
  for (let i = 1; i <= 24; i += 1) {
    HOTKEY_LABELS[`f${i}`] = `F${i} 功能键`;
  }
  for (let i = 0; i <= 9; i += 1) {
    HOTKEY_LABELS[String(i)] = `数字键 ${i}`;
    HOTKEY_LABELS[`numpad_${i}`] = `小键盘 ${i}`;
  }
  for (let code = 65; code <= 90; code += 1) {
    const ch = String.fromCharCode(code);
    HOTKEY_LABELS[ch.toLowerCase()] = `字母键 ${ch}`;
  }

  function getHotkeyLabel(key) {
    const normalized = String(key || '').trim().toLowerCase();
    if (!normalized) return '未设置';
    return normalized.split('+').map((part) => HOTKEY_LABELS[part] || part).join(' + ');
  }

  function mapBrowserKeyEventToHotkey(e) {
    const code = String(e.code || '');
    const key = String(e.key || '');
    if (code === 'Escape' || key === 'Escape') return '__cancel__';
    if (code === 'AltRight') return 'right_alt';
    if (code === 'AltLeft') return 'left_alt';
    if (code === 'ControlRight') return 'right_ctrl';
    if (code === 'ControlLeft') return 'left_ctrl';
    if (code === 'ShiftRight') return 'right_shift';
    if (code === 'ShiftLeft') return 'left_shift';
    if (code === 'CapsLock') return 'caps_lock';
    if (code === 'Tab') return 'tab';
    if (code === 'Backquote') return 'backquote';
    if (code === 'Insert') return 'insert';
    if (code === 'Delete') return 'delete';
    if (code === 'Home') return 'home';
    if (code === 'End') return 'end';
    if (code === 'PageUp') return 'page_up';
    if (code === 'PageDown') return 'page_down';
    if (code === 'Pause') return 'pause';
    if (code === 'ScrollLock') return 'scroll_lock';
    if (/^F([1-9]|1[0-9]|2[0-4])$/.test(code)) return code.toLowerCase();
    if (/^Key([A-Z])$/.test(code)) return code.slice(3).toLowerCase();
    if (/^Digit([0-9])$/.test(code)) return code.slice(5);
    if (/^Numpad([0-9])$/.test(code)) return `numpad_${code.slice(6)}`;
    return null;
  }

  function mapBrowserMouseEventToHotkey(e) {
    // Safety rule: strictly ignore left (0) and right (2) mouse buttons
    if (e.button === 1) return 'mouse_middle';
    if (e.button === 3) return 'mouse_x1';
    if (e.button === 4) return 'mouse_x2';
    return null;
  }

  async function captureHotkey() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/hotkey/capture', {
        method: 'POST',
        body: '{}',
      }, 12000);
    }

    // Mock mode: listen once for keyboard or mouse middle/side button (8s timeout, Esc cancels)
    return new Promise((resolve) => {
      let settled = false;
      let timer = null;
      const modifiers = new Set();

      const finish = (result) => {
        if (settled) return;
        settled = true;
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
        global.removeEventListener('keydown', onKeyDown, true);
        global.removeEventListener('keyup', onKeyUp, true);
        global.removeEventListener('mousedown', onMouseDown, true);
        resolve(result);
      };

      const captureBinding = (primary) => {
        const keys = HOTKEY_MODIFIERS.filter((key) => modifiers.has(key));
        if (primary) keys.push(primary);
        const hotkey = keys.join('+');
        finish({ status: 'captured', hotkey, label: getHotkeyLabel(hotkey) });
      };

      const onKeyDown = (e) => {
        const mapped = mapBrowserKeyEventToHotkey(e);
        if (!mapped) return;
        e.preventDefault();
        e.stopPropagation();
        if (mapped === '__cancel__') {
          finish({ status: 'cancelled', hotkey: null, label: null });
          return;
        }
        if (e.repeat) return;
        if (HOTKEY_MODIFIERS.includes(mapped)) modifiers.add(mapped);
        else captureBinding(mapped);
      };

      const onKeyUp = (e) => {
        if (!modifiers.has(mapBrowserKeyEventToHotkey(e))) return;
        e.preventDefault();
        e.stopPropagation();
        captureBinding();
      };

      const onMouseDown = (e) => {
        const mapped = mapBrowserMouseEventToHotkey(e);
        if (!mapped) return;
        e.preventDefault();
        e.stopPropagation();
        captureBinding(mapped);
      };

      global.addEventListener('keydown', onKeyDown, true);
      global.addEventListener('keyup', onKeyUp, true);
      global.addEventListener('mousedown', onMouseDown, true);
      timer = setTimeout(() => {
        finish({ status: 'timeout', hotkey: null, label: null });
      }, 8000);
    });
  }

  /* --------------------------------------------------------------------------
     V7 Multi-File Offline Term Extraction (POST /api/glossary/extract-files)
     -------------------------------------------------------------------------- */
  const MOCK_TEXT_EXTENSIONS = new Set([
    '.txt', '.md', '.py', '.cs', '.js', '.ts', '.jsx', '.tsx',
    '.json', '.yaml', '.yml', '.tex', '.csv', '.log', '.html', '.xml', '.ini', '.toml',
  ]);

  function getFileExtension(name) {
    const str = String(name || '').trim().toLowerCase();
    const idx = str.lastIndexOf('.');
    return idx >= 0 ? str.slice(idx) : '';
  }

  async function extractGlossaryFiles(files) {
    const list = Array.from(files || []).filter(Boolean);
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      const formData = new FormData();
      list.forEach((file) => {
        formData.append('files', file, file.name);
      });
      const res = await fetchWithTimeout(`${getApiBase()}/api/glossary/extract-files`, {
        method: 'POST',
        body: formData,
      }, 15000);
      if (!res.ok) {
        let errDetail = `HTTP ${res.status}`;
        try {
          const data = await res.json();
          if (data && (data.error_message || data.detail || data.message)) {
            errDetail = data.error_message || data.detail || data.message;
          }
        } catch {
          // ignore json parse error
        }
        throw new Error(errDetail);
      }
      return res.json();
    }

    await delay(220);
    const processedFiles = [];
    const skippedFiles = [];
    const chunks = [];

    for (const file of list) {
      const ext = getFileExtension(file.name);
      if (MOCK_TEXT_EXTENSIONS.has(ext) || (file.type && file.type.startsWith('text/'))) {
        try {
          const text = typeof file.text === 'function' ? await file.text() : '';
          if (text && text.trim()) {
            chunks.push(text);
          }
          processedFiles.push(file.name);
        } catch {
          skippedFiles.push(file.name);
        }
      } else if (ext === '.docx') {
        try {
          const raw = typeof file.text === 'function' ? await file.text() : '';
          if (raw && !raw.startsWith('PK')) {
            chunks.push(raw);
          } else {
            chunks.push('Kalman 滤波 卡尔曼滤波 LD600-I SenseVoice-Small WebView2 巴别塔');
          }
          processedFiles.push(file.name);
        } catch {
          skippedFiles.push(file.name);
        }
      } else {
        skippedFiles.push(file.name);
      }
    }

    const extracted = runMockExtractTerms(chunks.join('\n'));
    return {
      candidates: extracted.candidates,
      existing_skipped: extracted.existing_skipped,
      processed_files: processedFiles,
      skipped_files: skippedFiles,
    };
  }

  async function getSettings() {
    const live = await requestJson('/api/settings');
    if (live) return live;
    await delay(120);
    return clone(mockStore.settings);
  }

  async function saveSettings(payload) {
    const next = {
      ...payload,
      auto_enter: false, // V1/Stage 2 hard rule: never auto-send Enter
    };
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      if (!isSameOriginHosted()) {
        delete next.launch_on_startup;
      }
      return requestJson('/api/settings', {
        method: 'PUT',
        body: JSON.stringify(next),
      });
    }

    await delay(240);
    mockStore.settings = { ...mockStore.settings, ...next, auto_enter: false };
    return clone(mockStore.settings);
  }

  async function getHistory(limit = 30) {
    const live = await requestJson(`/api/history?limit=${encodeURIComponent(limit)}`);
    if (live) return live;
    await delay(150);
    return clone(mockStore.history.slice(0, limit));
  }

  async function getDevices() {
    const live = await requestJson('/api/devices');
    if (live) return live;
    await delay(120);
    return clone(mockStore.devices);
  }

  function getMockModelEntry(engine) {
    return mockStore.models.find((m) => m.engine === engine) || null;
  }

  function buildMockRuntime() {
    const s = mockStore.settings;
    const engine = s.stt_engine === 'mock' ? 'mock' : 'paraformer_zh';
    const modelEntry = getMockModelEntry('paraformer_zh');
    const isModelReady = modelEntry ? Boolean(modelEntry.ready) : Boolean(s.model_ready);
    const isPunctReady = modelEntry
      ? Boolean(modelEntry.punct_ready)
      : Boolean(mockStore.runtime.punct_ready);
    return {
      stt_engine: engine,
      model_ready: isModelReady,
      punct_ready: isPunctReady,
      model_dir: 'models/paraformer-zh',
      active_device: 'cpu',
      engines: {
        paraformer_zh: {
          ready: isModelReady,
          punct_ready: isPunctReady,
          device: 'cpu',
          model_dir: 'models/paraformer-zh',
          punct_model_dir: 'models/punct-ct-transformer',
        },
      },
      download_hint: 'python scripts/download_model.py paraformer-zh',
    };
  }

  async function getRuntime() {
    const live = await requestJson('/api/runtime');
    if (live) return live;
    await delay(120);
    return buildMockRuntime();
  }

  /* --------------------------------------------------------------------------
     Single-Engine Model Catalog & Download Manager (Paraformer-zh + CT-Transformer)
     -------------------------------------------------------------------------- */
  const MOCK_DOWNLOAD_FILES = {
    paraformer_zh: [
      'paraformer-zh/model.int8.onnx',
      'paraformer-zh/tokens.txt',
      'punct-ct-transformer/model.onnx',
    ],
  };
  let mockDownloadTimer = null;

  function clearMockDownloadTimer() {
    if (mockDownloadTimer) {
      clearInterval(mockDownloadTimer);
      mockDownloadTimer = null;
    }
  }

  async function getModels() {
    const live = await requestJson('/api/models');
    if (live) return live;
    await delay(80);
    const models = clone(mockStore.models).map((m) => ({
      ...m,
      preferred_device: 'cpu',
      effective_device: 'cpu',
    }));
    return {
      models,
      download: clone(mockStore.download),
    };
  }

  async function startModelDownload(engine = 'paraformer_zh') {
    const targetEngine = String(engine || 'paraformer_zh').trim() || 'paraformer_zh';
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/models/download', {
        method: 'POST',
        body: JSON.stringify({ engine: targetEngine }),
      }, 10000);
    }

    await delay(60);
    const entry = getMockModelEntry(targetEngine);
    if (!entry) {
      throw new Error(`不支持的模型引擎：${targetEngine}`);
    }
    if (entry.ready && entry.punct_ready !== false) {
      return {
        ok: true,
        already_ready: true,
        download: clone(mockStore.download),
      };
    }
    if (
      mockStore.download.status === 'downloading' ||
      mockStore.download.status === 'verifying'
    ) {
      throw new Error('当前已有模型正在下载，请等待完成或先取消');
    }

    clearMockDownloadTimer();
    const totalBytes = Number(entry.approx_bytes) || 294000000;
    const files = MOCK_DOWNLOAD_FILES[targetEngine] || ['model.int8.onnx'];
    let step = 0;
    const totalSteps = 10;

    mockStore.download = {
      status: 'downloading',
      engine: targetEngine,
      downloaded_bytes: 0,
      total_bytes: totalBytes,
      percent: 0.0,
      speed_bps: 14.8 * 1024 * 1024,
      current_file: files[0],
      error: null,
    };

    mockDownloadTimer = setInterval(() => {
      if (mockStore.download.status !== 'downloading' && mockStore.download.status !== 'verifying') {
        clearMockDownloadTimer();
        return;
      }
      step += 1;
      if (step < totalSteps) {
        const pct = Number(((step / totalSteps) * 100).toFixed(1));
        const downloaded = Math.round((totalBytes * step) / totalSteps);
        const fileIdx = Math.min(files.length - 1, Math.floor((step / totalSteps) * files.length));
        const speedMbps = 12.2 + ((step * 3) % 7) * 0.9;
        mockStore.download = {
          status: 'downloading',
          engine: targetEngine,
          downloaded_bytes: downloaded,
          total_bytes: totalBytes,
          percent: pct,
          speed_bps: Math.round(speedMbps * 1024 * 1024),
          current_file: files[fileIdx],
          error: null,
        };
      } else {
        clearMockDownloadTimer();
        entry.ready = true;
        entry.punct_ready = true;
        mockStore.runtime.punct_ready = true;
        mockStore.settings.model_ready = true;
        mockStore.download = {
          status: 'completed',
          engine: targetEngine,
          downloaded_bytes: totalBytes,
          total_bytes: totalBytes,
          percent: 100.0,
          speed_bps: 0.0,
          current_file: '',
          error: null,
        };
      }
    }, 200);

    return {
      ok: true,
      download: clone(mockStore.download),
    };
  }

  async function cancelModelDownload() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/models/download', {
        method: 'DELETE',
      }, 10000);
    }

    await delay(40);
    clearMockDownloadTimer();
    mockStore.download = {
      ...mockStore.download,
      status: 'cancelled',
      speed_bps: 0.0,
      error: null,
    };
    return clone(mockStore.download);
  }

  async function getModelDownloadStatus() {
    const live = await requestJson('/api/models/download');
    if (live) return live;
    return clone(mockStore.download);
  }

  /* --------------------------------------------------------------------------
     Recording Control & Mock SSE State Machine (V2.5 Click-to-Record)
     -------------------------------------------------------------------------- */
  const mockEventListeners = new Set();
  const MOCK_VOICE_SAMPLES = [
    '帮我用奥卡叫科德克斯查一下优大步留比和老弟600的定位参数，顺便核对一下卡尔曼滤波与WebView2的采样延迟',
    '在工作树里跑一下 git 迪夫，确认反重力里的配置已经生效，离线引擎 SenseVoice 切段停顿改为一点二秒后不再吞字',
    '请把刚才的锚点Anchor测试结果整理成回执发给奥卡，重点标注巴别塔模块与LD600-I的实测误差范围，方便后续团队复核与归档',
  ];
  const MOCK_LONG_TRANSCRIPT_SAMPLE =
    '帮我用Orca叫Codex复核一下UWB和LD600-I的测距日志，重点确认卡尔曼滤波参数、WebView2渲染帧率以及SenseVoice停顿切段防吞字效果；如果云端校对超时则自动无感回退纯离线模式，保证在worktree里执行git diff前所有术语与标点都准确无误。';
  let mockSampleIdx = 0;
  let mockRecordTimer = null;
  let mockTranscribeTimer = null;
  let mockRecordStartAt = 0;

  function resolveMockSource() {
    const s = mockStore.settings || {};
    if (s.cloud_enabled) {
      return s.cloud_mode === 'stt' ? 'cloud_stt' : 'cloud_polish';
    }
    if (s.stt_engine === 'mock') return 'offline_mock';
    return 'offline_paraformer';
  }

  function clearMockTimers() {
    if (mockRecordTimer) {
      clearInterval(mockRecordTimer);
      mockRecordTimer = null;
    }
    if (mockTranscribeTimer) {
      clearTimeout(mockTranscribeTimer);
      mockTranscribeTimer = null;
    }
  }

  function emitMockState(patch) {
    mockStore.state = {
      ...mockStore.state,
      ...patch,
      timestamp: Date.now(),
    };
    const snapshot = clone(mockStore.state);
    mockEventListeners.forEach((fn) => {
      try {
        fn(snapshot);
      } catch {
        // isolate listener errors
      }
    });
    return snapshot;
  }

  async function startRecording() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/recording/start', {
        method: 'POST',
        body: '{}',
      });
    }

    if (mockStore.state.status === 'recording' || mockStore.state.status === 'transcribing') {
      return clone(mockStore.state);
    }

    clearMockTimers();
    mockRecordStartAt = Date.now();
    const initial = emitMockState({
      status: 'recording',
      level: 0.28,
      duration_ms: 0,
      source: null,
      error_code: null,
      error_message: null,
    });

    let tick = 0;
    mockRecordTimer = setInterval(() => {
      if (mockStore.state.status !== 'recording') {
        clearMockTimers();
        return;
      }
      tick += 1;
      const elapsed = Date.now() - mockRecordStartAt;
      const wave = 0.22 + 0.56 * Math.abs(Math.sin(tick * 0.45)) * (0.65 + 0.35 * Math.cos(tick * 0.19));
      emitMockState({
        status: 'recording',
        level: Number(Math.min(0.96, Math.max(0.08, wave)).toFixed(3)),
        duration_ms: elapsed,
      });
    }, 90);

    return initial;
  }

  async function stopRecording() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/recording/stop', {
        method: 'POST',
        body: '{}',
      });
    }

    if (mockStore.state.status !== 'recording') {
      return clone(mockStore.state);
    }

    clearMockTimers();
    const finalDuration = Math.max(400, Date.now() - mockRecordStartAt);
    const transcribing = emitMockState({
      status: 'transcribing',
      level: 0,
      duration_ms: finalDuration,
      error_code: null,
      error_message: null,
    });

    mockTranscribeTimer = setTimeout(() => {
      mockTranscribeTimer = null;
      const rawText = MOCK_VOICE_SAMPLES[mockSampleIdx % MOCK_VOICE_SAMPLES.length];
      mockSampleIdx += 1;
      const result = runMockGlossaryTest(rawText);
      const source = resolveMockSource();

      if (mockHelpers._nextErrorPreset) {
        const preset = mockHelpers._nextErrorPreset;
        mockHelpers._nextErrorPreset = null;
        if (preset === 'target_closed') {
          emitMockState({
            status: 'error',
            level: 0,
            duration_ms: finalDuration,
            raw_text: result.raw_text,
            text: result.corrected_text,
            corrections_applied: result.corrections_applied,
            source,
            error_code: 'TARGET_WINDOW_CLOSED',
            error_message: '原目标输入窗口已关闭，未能自动粘贴。识别文本已保留在下方，可直接一键复制。',
          });
          return;
        }
        emitMockState({
          status: 'error',
          level: 0,
          duration_ms: finalDuration,
          raw_text: '',
          text: '',
          corrections_applied: [],
          source: null,
          error_code: 'AUDIO_SILENT',
          error_message: '未检测到有效语音输入，请检查麦克风是否静音或在设置中切换输入设备。',
        });
        return;
      }

      const historyEntry = {
        id: `hist-mock-${Date.now()}`,
        timestamp: Date.now(),
        raw_text: result.raw_text,
        text: result.corrected_text,
        corrections_applied: result.corrections_applied,
        duration_ms: finalDuration,
        source,
      };
      mockStore.history.unshift(historyEntry);
      if (mockStore.history.length > 30) {
        mockStore.history.length = 30;
      }

      emitMockState({
        status: 'pasted',
        level: 0,
        duration_ms: finalDuration,
        raw_text: result.raw_text,
        text: result.corrected_text,
        corrections_applied: result.corrections_applied,
        source,
        error_code: null,
        error_message: null,
      });
    }, 620);

    return transcribing;
  }

  async function toggleRecording() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/recording/toggle', {
        method: 'POST',
        body: '{}',
      });
    }

    if (mockStore.state.status === 'recording') {
      return stopRecording();
    }
    if (mockStore.state.status === 'transcribing') {
      return clone(mockStore.state);
    }
    return startRecording();
  }

  async function cancelRecording() {
    if (!backendChecked) await probeBackend();
    if (!runtimeMockMode) {
      return requestJson('/api/recording/cancel', {
        method: 'POST',
        body: '{}',
      });
    }

    clearMockTimers();
    return emitMockState({
      status: 'idle',
      level: 0,
      duration_ms: 0,
      source: null,
      error_code: null,
      error_message: null,
    });
  }

  /**
   * Subscribe to GET /api/events (SSE) when live backend is connected,
   * or local mock event stream when running in ?mock=1 / offline fallback mode.
   * Returns unsubscribe function.
   */
  function subscribeEvents(onEvent, onConnectionChange) {
    let es = null;
    let closed = false;
    let reconnectTimer = null;

    if (runtimeMockMode) {
      mockEventListeners.add(onEvent);
      if (onConnectionChange) onConnectionChange('mock');
      try {
        onEvent(clone(mockStore.state));
      } catch {
        // ignore listener errors
      }
      return () => {
        closed = true;
        mockEventListeners.delete(onEvent);
      };
    }

    function connect() {
      if (closed || runtimeMockMode) return;
      try {
        es = new EventSource(`${getApiBase()}/api/events`);
        es.onopen = () => {
          if (onConnectionChange) onConnectionChange('connected');
        };
        es.onmessage = (ev) => {
          if (!ev.data) return;
          try {
            const payload = JSON.parse(ev.data);
            onEvent(payload);
          } catch {
            // ignore malformed event payload
          }
        };
        es.onerror = () => {
          if (es) {
            es.close();
            es = null;
          }
          if (onConnectionChange) onConnectionChange('reconnecting');
          if (!closed && !runtimeMockMode) {
            reconnectTimer = setTimeout(connect, 2000);
          }
        };
      } catch {
        if (onConnectionChange) onConnectionChange('disconnected');
      }
    }

    connect();

    return () => {
      closed = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (es) es.close();
    };
  }

  const mockHelpers = {
    setModelReady(ready) {
      const flag = Boolean(ready);
      mockStore.settings.model_ready = flag;
      mockStore.runtime.punct_ready = flag;
      const entry = getMockModelEntry('paraformer_zh');
      if (entry) {
        entry.ready = flag;
        entry.punct_ready = flag;
      }
    },
    setPunctReady(ready) {
      const flag = Boolean(ready);
      mockStore.runtime.punct_ready = flag;
      const entry = getMockModelEntry('paraformer_zh');
      if (entry) {
        entry.punct_ready = flag;
      }
    },
    setHistoryEmpty(empty) {
      if (empty) {
        mockHelpers._savedHistory = clone(mockStore.history);
        mockStore.history = [];
      } else if (mockHelpers._savedHistory) {
        mockStore.history = clone(mockHelpers._savedHistory);
      }
    },
    emitMockError(preset) {
      clearMockTimers();
      if (preset === 'target_closed') {
        const result = runMockGlossaryTest(MOCK_VOICE_SAMPLES[0]);
        return emitMockState({
          status: 'error',
          level: 0,
          duration_ms: 2400,
          raw_text: result.raw_text,
          text: result.corrected_text,
          corrections_applied: result.corrections_applied,
          source: resolveMockSource(),
          error_code: 'TARGET_WINDOW_CLOSED',
          error_message: '原目标输入窗口已关闭，未能自动粘贴。识别文本已保留，可直接一键复制。',
        });
      }
      return emitMockState({
        status: 'error',
        level: 0,
        duration_ms: 1200,
        raw_text: '',
        text: '',
        corrections_applied: [],
        source: null,
        error_code: 'MIC_UNAVAILABLE',
        error_message: '未能读取麦克风音频（设备静音或被占用），请检查权限或切换输入设备后重试。',
      });
    },
    resetMockVoiceState() {
      clearMockTimers();
      return emitMockState({
        status: 'idle',
        level: 0,
        duration_ms: 0,
        raw_text: '',
        text: '',
        corrections_applied: [],
        source: null,
        error_code: null,
        error_message: null,
      });
    },
    emitMockLongTranscript() {
      clearMockTimers();
      return emitMockState({
        status: 'pasted',
        level: 0,
        duration_ms: 4280,
        raw_text: MOCK_LONG_TRANSCRIPT_SAMPLE,
        text: MOCK_LONG_TRANSCRIPT_SAMPLE,
        corrections_applied: [],
        source: resolveMockSource(),
        error_code: null,
        error_message: null,
      });
    },
    _nextErrorPreset: null,
    _savedHistory: null,
  };

  global.Voice2OrcaAPI = {
    getApiBase,
    normalizeLoopbackOrigin,
    isExplicitMock,
    isSameOriginHosted,
    isMockMode,
    onModeChange,
    probeBackend,
    getState,
    getGlossary,
    saveGlossary,
    testGlossary,
    extractGlossaryTerms,
    extractGlossaryFiles,
    captureHotkey,
    getHotkeyLabel,
    getSettings,
    saveSettings,
    setWindowMode,
    resizeWindow,
    getDevices,
    getRuntime,
    getModels,
    startModelDownload,
    cancelModelDownload,
    getModelDownloadStatus,
    getHistory,
    startRecording,
    stopRecording,
    toggleRecording,
    cancelRecording,
    subscribeEvents,
    mockHelpers,
  };
  global.Voice2TextAPI = global.Voice2OrcaAPI;
})(typeof window !== 'undefined' ? window : globalThis);
