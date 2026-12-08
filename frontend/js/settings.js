(function (global) {
  'use strict';

  const {
    cancelModelDownload,
    cancelRecording,
    captureHotkey,
    extractGlossaryFiles,
    getDevices,
    getGlossary,
    getHistory,
    getHotkeyLabel,
    getModelDownloadStatus,
    getModels,
    getRuntime,
    getSettings,
    getState,
    isMockMode,
    isSameOriginHosted,
    mockHelpers,
    probeBackend,
    resizeWindow,
    saveGlossary,
    saveSettings,
    setWindowMode,
    startModelDownload,
    subscribeEvents,
    toggleRecording,
  } = global.Voice2OrcaAPI;

/* --------------------------------------------------------------------------
   Application State
   -------------------------------------------------------------------------- */
const COMPACT_DEFAULT_WIDTH = 560;
const COMPACT_BASE_HEIGHT = 230;

const state = {
  windowMode: 'compact',
  windowSize: { width: COMPACT_DEFAULT_WIDTH, height: COMPACT_BASE_HEIGHT },
  glossary: { hotwords: [], replacements: [] },
  glossaryDirty: false,
  glossaryRevision: 0,
  settingsRevision: 0,
  selectedTranscriptTerm: '',
  inlineEditor: {
    open: false,
    origWord: '',
    error: '',
  },
  retainedTranscriptText: '',
  retainedTranscriptSource: null,
  justAddedTerm: '',
  cloudPanelOpen: false,
  extract: {
    files: [],
    candidates: [],
    existingSkipped: [],
    selected: new Set(),
  },
  hotkeyLabels: {},
  history: [],
  historySearch: '',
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
    theme: 'auto',
  },
  voice: {
    status: 'idle',
    level: 0,
    duration_ms: 0,
    text: '',
    raw_text: '',
    corrections_applied: [],
    source: null,
    error_code: null,
    error_message: null,
    timestamp: 0,
  },
  devices: {
    default_id: null,
    devices: [],
  },
  runtime: null,
  models: [
    {
      engine: 'paraformer_zh',
      name: 'Paraformer-zh + CT-Transformer 离线标点',
      ready: true,
      punct_ready: true,
      approx_size_label: '~280 MB',
      approx_bytes: 294000000,
    },
  ],
  modelDownload: {
    status: 'idle',
    engine: null,
    downloaded_bytes: 0,
    total_bytes: 0,
    percent: 0,
    speed_bps: 0,
    current_file: '',
    error: null,
  },
  busy: {
    saveGlossary: false,
    extractTerms: false,
    applyExtracted: false,
    captureHotkey: false,
    saveSettings: false,
    togglePin: false,
    windowMode: false,
    toggleRecord: false,
    refreshHistory: false,
    refreshDevices: false,
    refreshRuntime: false,
    quickAdd: false,
    addSelectedTerm: false,
  },
  mockEmptyHistory: false,
};

let voiceTickTimer = null;
let voiceRecordAnchorMs = 0;
let voiceRecordBaseDuration = 0;
let unsubscribeSse = null;
let statePollTimer = null;
let compactFlashTimer = null;
let compactFlashText = '';
let compactFlashIsWarning = false;
let lastPastedTimestamp = 0;
let compactResizeTimer = null;
let pendingCompactResizeForce = false;
let lastRequestedCompactHeight = COMPACT_BASE_HEIGHT;
let lastRenderedTranscriptKey = null;
let transcriptPointerDown = false;

// V11 Full Auto-Save State (serial queue + pending patch merge + debounce)
const CLOUD_DEBOUNCE_MS = 500;
const AUTOSAVE_SAVED_RESET_MS = 1800;
let lastSavedSettings = {};
let pendingSettingsPatch = {};
let settingsSaveInFlight = false;
let autosaveResetTimer = null;
const cloudInputDebounceTimers = {
  cloud_api_base: null,
  cloud_api_key: null,
  cloud_model: null,
};

let modelDownloadPollTimer = null;
let modelDownloadPollInFlight = false;
let modelDownloadCancelling = false;

const SOURCE_BADGE_MAP = {
  offline_paraformer: {
    label: '离线 · Paraformer',
    tone: 'offline',
    title: '转录来源：本地离线 Paraformer-zh + CT-Transformer 引擎',
  },
  offline_sensevoice: {
    label: '离线 · SenseVoice',
    tone: 'offline',
    title: '转录来源：本地离线 SenseVoice 引擎',
  },
  offline_qwen3: {
    label: '离线 · Qwen3',
    tone: 'offline',
    title: '转录来源：本地离线 Qwen3-ASR 1.7B 引擎',
  },
  offline_whisper: {
    label: '离线 · Whisper',
    tone: 'offline',
    title: '转录来源：本地离线 Whisper Large-v3 引擎',
  },
  offline_mock: {
    label: '离线 · Mock',
    tone: 'neutral',
    title: '转录来源：本地 Mock 演示引擎',
  },
  cloud_polish: {
    label: '联网 · 云端校对',
    tone: 'cloud',
    title: '转录来源：本地识别后经云端语义校对',
  },
  cloud_stt: {
    label: '联网 · 云端识别',
    tone: 'cloud',
    title: '转录来源：云端语音识别接口',
  },
  fallback_offline: {
    label: '离线兜底（云端未通）',
    tone: 'fallback',
    title: '转录来源：云端超时或不可用，已自动无感回退本地离线结果',
  },
};

function getSourceBadgeMeta(source) {
  if (typeof source !== 'string') return null;
  const key = source.trim();
  if (!key) return null;
  return SOURCE_BADGE_MAP[key] || null;
}

function getActiveTranscriptText() {
  return String(state.voice.text || state.retainedTranscriptText || '').trim();
}

function getActiveTranscriptSource() {
  const src = state.voice.source || state.retainedTranscriptSource || null;
  return typeof src === 'string' && src.trim() ? src.trim() : null;
}
let compactResizeObserver = null;
let justAddedTermTimer = null;

/* --------------------------------------------------------------------------
   DOM References
   -------------------------------------------------------------------------- */
const el = {
  // V5 560px Adaptive Compact Window
  compactStage: document.getElementById('compact-stage'),
  compactWindow: document.getElementById('compact-window'),
  compactDock: document.getElementById('compact-dock'),
  compactTitle: document.getElementById('compact-title'),
  compactModePill: document.getElementById('compact-mode-pill'),
  compactEnginePill: document.getElementById('compact-engine-pill'),
  compactPinBtn: document.getElementById('compact-pin-btn'),
  compactExpandBtn: document.getElementById('compact-expand-btn'),
  compactWave: document.getElementById('compact-wave'),
  compactBars: Array.from(document.querySelectorAll('#compact-wave .compact-bar')),
  compactTimer: document.getElementById('compact-timer'),
  compactBottomRow: document.getElementById('compact-bottom-row'),
  compactStatusLine: document.getElementById('compact-status-line'),
  compactTranscriptPane: document.getElementById('compact-transcript-pane'),
  compactTranscriptLabel: document.getElementById('compact-transcript-label'),
  compactSourceBadge: document.getElementById('compact-source-badge'),
  compactTermCountBadge: document.getElementById('compact-term-count-badge'),
  compactCopyBtn: document.getElementById('compact-copy-btn'),
  compactAddTermBtn: document.getElementById('compact-add-term-btn'),
  compactAddTermLabel: document.getElementById('compact-add-term-label'),
  compactTranscriptContent: document.getElementById('compact-transcript-content'),
  compactInlineEditor: document.getElementById('compact-inline-editor'),
  compactInlineOrig: document.getElementById('compact-inline-orig'),
  compactInlineOrigPrefix: document.getElementById('compact-inline-orig-prefix'),
  compactInlineOrigText: document.getElementById('compact-inline-orig-text'),
  compactInlineInput: document.getElementById('compact-inline-input'),
  compactInlineSubmit: document.getElementById('compact-inline-submit'),
  compactInlineCancel: document.getElementById('compact-inline-cancel'),
  compactInlineError: document.getElementById('compact-inline-error'),
  compactHeightCapHint: document.getElementById('compact-height-cap-hint'),
  compactMockMeta: document.getElementById('compact-mock-meta'),
  compactMockLongBtn: document.getElementById('compact-mock-long-btn'),
  compactMockErrMicBtn: document.getElementById('compact-mock-err-mic-btn'),
  compactMockErrWinBtn: document.getElementById('compact-mock-err-win-btn'),
  compactMockResetBtn: document.getElementById('compact-mock-reset-btn'),
  compactMockExpandBtn: document.getElementById('compact-mock-expand-btn'),

  // V3 Expanded Header Controls
  expandedShell: document.getElementById('expanded-shell'),
  collapseWindowBtn: document.getElementById('collapse-window-btn'),
  alwaysOnTopBtn: document.getElementById('always-on-top-btn'),
  alwaysOnTopLabel: document.getElementById('always-on-top-label'),
  offlinePill: document.getElementById('offline-status-pill'),
  offlineText: document.getElementById('offline-status-text'),
  errorBanner: document.getElementById('global-error-banner'),
  errorText: document.getElementById('global-error-text'),
  retryLoadBtn: document.getElementById('retry-load-btn'),

  tabBtns: Array.from(document.querySelectorAll('.tab-btn')),
  tabCountGlossary: document.getElementById('tab-count-glossary'),
  tabCountHistory: document.getElementById('tab-count-history'),

  // Glossary
  dirtyIndicator: document.getElementById('dirty-indicator'),
  saveGlossaryBtn: document.getElementById('save-glossary-btn'),
  hotwordForm: document.getElementById('hotword-form'),
  hotwordInput: document.getElementById('hotword-input'),
  addHotwordBtn: document.getElementById('add-hotword-btn'),
  hotwordPool: document.getElementById('hotword-pool'),
  addRuleBtn: document.getElementById('add-rule-btn'),
  rulesTbody: document.getElementById('rules-tbody'),
  rulesEmpty: document.getElementById('rules-empty'),

  // V7 Multi-File Offline Document Term Extractor
  docExtractSurface: document.getElementById('doc-extract-surface'),
  extractFileInput: document.getElementById('extract-file-input'),
  extractDropzone: document.getElementById('extract-dropzone'),
  extractFileList: document.getElementById('extract-file-list'),
  extractFileCount: document.getElementById('extract-file-count'),
  extractAddMoreBtn: document.getElementById('extract-add-more-btn'),
  extractClearFilesBtn: document.getElementById('extract-clear-files-btn'),
  extractFileItems: document.getElementById('extract-file-items'),
  extractSampleBtn: document.getElementById('extract-sample-btn'),
  extractPickBtn: document.getElementById('extract-pick-btn'),
  extractTermsBtn: document.getElementById('extract-terms-btn'),
  extractFeedback: document.getElementById('extract-feedback'),
  extractResults: document.getElementById('extract-results'),
  extractSummary: document.getElementById('extract-summary'),
  extractSkippedBadge: document.getElementById('extract-skipped-badge'),
  extractSelectAllBtn: document.getElementById('extract-select-all-btn'),
  extractClearSelectionBtn: document.getElementById('extract-clear-selection-btn'),
  extractCandidatesPool: document.getElementById('extract-candidates-pool'),
  extractApplyBtn: document.getElementById('extract-apply-btn'),

  // History
  historySearch: document.getElementById('history-search'),
  refreshHistoryBtn: document.getElementById('refresh-history-btn'),
  mockToggleEmptyBtn: document.getElementById('mock-toggle-empty-btn'),
  historyList: document.getElementById('history-list'),
  historyEmpty: document.getElementById('history-empty'),

  // V7 Compact Runtime Strip & Settings
  runtimeStrip: document.getElementById('runtime-strip'),
  runtimeStripState: document.getElementById('runtime-strip-state'),
  runtimeStripEngine: document.getElementById('runtime-strip-engine'),
  runtimeStripDevice: document.getElementById('runtime-strip-device'),
  refreshRuntimeBtn: document.getElementById('refresh-runtime-btn'),
  mockToggleModelBtn: document.getElementById('mock-toggle-model-btn'),

  settingsFormSurface: document.getElementById('settings-form-surface'),
  engineStatusCard: document.getElementById('engine-status-card'),
  engineAsrBadge: document.getElementById('engine-asr-badge'),
  enginePunctBadge: document.getElementById('engine-punct-badge'),
  engineDownloadAction: document.getElementById('engine-download-action'),
  engineDownloadBtn: document.getElementById('engine-download-btn'),
  engineDownloadBtnText: document.getElementById('engine-download-btn-text'),
  engineDownloadHintNote: document.getElementById('engine-download-hint-note'),
  engineDownloadProgress: document.getElementById('engine-download-progress'),
  engineProgressFill: document.getElementById('engine-progress-fill'),
  engineProgressText: document.getElementById('engine-progress-text'),
  engineDownloadCancel: document.getElementById('engine-download-cancel'),
  hotkeyRecorder: document.getElementById('hotkey-recorder'),
  hotkeyDisplayPill: document.getElementById('hotkey-display-pill'),
  hotkeyLabelText: document.getElementById('hotkey-label-text'),
  hotkeyCodeText: document.getElementById('hotkey-code-text'),
  captureHotkeyBtn: document.getElementById('capture-hotkey-btn'),
  hotkeyModeBtn: document.getElementById('hotkey-mode-btn'),
  hotkeyHelpText: document.getElementById('hotkey-help-text'),
  settingInputDevice: document.getElementById('setting-input-device'),
  settingMicWarmStandby: document.getElementById('setting-mic-warm-standby'),
  refreshDevicesBtn: document.getElementById('refresh-devices-btn'),
  deviceHelpText: document.getElementById('device-help-text'),
  settingLaunchStartup: document.getElementById('setting-launch-startup'),
  startupSwitchLabel: document.getElementById('startup-switch-label'),
  startupHelpText: document.getElementById('startup-help-text'),
  settingsAutosaveStatus: document.getElementById('settings-autosave-status'),
  settingsAutosaveText: document.getElementById('settings-autosave-text'),

  // V5 Streaming Paste & Optional Cloud Settings
  streamingPastePicker: document.getElementById('streaming-paste-picker'),
  cloudCollapsible: document.getElementById('cloud-collapsible'),
  cloudCollapsibleToggle: document.getElementById('cloud-collapsible-toggle'),
  cloudCollapsibleBody: document.getElementById('cloud-collapsible-body'),
  cloudStatusBadge: document.getElementById('cloud-status-badge'),
  settingCloudEnabled: document.getElementById('setting-cloud-enabled'),
  cloudFieldsGroup: document.getElementById('cloud-fields-group'),
  settingCloudMode: document.getElementById('setting-cloud-mode'),
  settingCloudApiBase: document.getElementById('setting-cloud-api-base'),
  settingCloudApiKey: document.getElementById('setting-cloud-api-key'),
  toggleCloudKeyBtn: document.getElementById('toggle-cloud-key-btn'),
  settingCloudModel: document.getElementById('setting-cloud-model'),

  // Quick-Add Modal
  qaModal: document.getElementById('quick-add-modal'),
  qaWrong: document.getElementById('qa-wrong'),
  qaRight: document.getElementById('qa-right'),
  qaCase: document.getElementById('qa-case'),
  qaCancel: document.getElementById('qa-cancel'),
  qaConfirm: document.getElementById('qa-confirm'),

  // Toast
  toastStack: document.getElementById('toast-stack'),
};

/* --------------------------------------------------------------------------
   Utilities: Toast, Button Loading Lock, Theme
   -------------------------------------------------------------------------- */
function showToast(message, type = 'info') {
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  toast.textContent = message;
  el.toastStack.appendChild(toast);

  while (el.toastStack.children.length > 3) {
    el.toastStack.removeChild(el.toastStack.firstChild);
  }

  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateY(6px)';
    toast.style.transition = 'opacity 160ms ease, transform 160ms ease';
    setTimeout(() => toast.remove(), 180);
  }, 2600);
}

function setBtnLoading(button, isLoading, loadingLabel, defaultLabel) {
  button.disabled = isLoading;
  if (isLoading) {
    button.replaceChildren();
    const spinner = document.createElement('span');
    spinner.className = 'btn-spinner';
    spinner.setAttribute('aria-hidden', 'true');
    const txt = document.createElement('span');
    txt.textContent = loadingLabel;
    button.append(spinner, txt);
  } else {
    button.textContent = defaultLabel;
  }
}

const THEME_MODES = ['auto', 'light', 'dark'];

function normalizeTheme(mode) {
  return THEME_MODES.includes(mode) ? mode : 'auto';
}

function applyTheme(mode) {
  const valid = normalizeTheme(mode);
  if (valid === 'auto') {
    document.documentElement.removeAttribute('data-theme');
  } else {
    document.documentElement.setAttribute('data-theme', valid);
  }
  try {
    localStorage.setItem('voice2text_theme', valid);
  } catch {
    // ignore storage restriction
  }
  document.querySelectorAll('[data-theme-set]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.themeSet === valid);
  });
}

/* V10: 点击主题按钮时先立即上视觉，再写入 config/settings.local.yaml（后端为最终权威值）。
   localStorage 仅用于首次挂载前防闪白，不再作为权威来源。 */
async function handleSetTheme(mode) {
  const valid = normalizeTheme(mode);
  applyTheme(valid);
  state.settings.theme = valid;

  if (isMockMode()) {
    lastSavedSettings.theme = valid;
    return;
  }

  try {
    const updated = await saveSettings({ theme: valid });
    if (updated && typeof updated.theme === 'string') {
      state.settings.theme = normalizeTheme(updated.theme);
    }
    lastSavedSettings.theme = state.settings.theme;
  } catch (err) {
    const detail = err && err.message ? err.message : '保存失败';
    showToast(`主题保存失败：${detail}`, 'warning');
  }
}

function formatTime(ts) {
  const d = new Date(Number(ts) || Date.now());
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatDurationSec(ms) {
  return `${(Math.max(0, Number(ms) || 0) / 1000).toFixed(1)}s`;
}

function splitWrongTerms(str) {
  return String(str || '')
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

async function copyTextToClipboard(text) {
  const value = String(text || '');
  if (!value) return false;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Fallback below for file:// or restricted contexts
    }
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.pointerEvents = 'none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return Boolean(ok);
  } catch {
    return false;
  }
}

function isGlossarySaving() {
  return Boolean(
    state.busy.saveGlossary ||
    state.busy.quickAdd ||
    state.busy.applyExtracted ||
    state.busy.addSelectedTerm,
  );
}

function bumpGlossaryRevision() {
  state.glossaryRevision += 1;
}

function bumpSettingsRevision() {
  state.settingsRevision += 1;
}

function isStartupControlRestricted() {
  return !isMockMode() && !isSameOriginHosted();
}

function setGlossaryEditingLocked(locked) {
  const flag = Boolean(locked);
  el.hotwordInput.disabled = flag;
  if (el.addHotwordBtn) el.addHotwordBtn.disabled = flag;
  el.addRuleBtn.disabled = flag;
  el.hotwordPool.classList.toggle('glossary-locked', flag);
  el.rulesTbody.classList.toggle('glossary-locked', flag);
  el.hotwordPool.querySelectorAll('button').forEach((btn) => {
    btn.disabled = flag;
  });
  el.rulesTbody.querySelectorAll('input, button').forEach((ctrl) => {
    ctrl.disabled = flag;
  });
  if (el.extractApplyBtn) {
    el.extractApplyBtn.disabled = flag || state.extract.selected.size === 0;
  }
  if (el.extractCandidatesPool) {
    el.extractCandidatesPool.querySelectorAll('button').forEach((btn) => {
      btn.disabled = flag;
    });
  }
}

/* --------------------------------------------------------------------------
   V9 Window Mode Management (compact 560x230+ <-> expanded 760x600)
   & Zero-Scrollbar Auto-Resize + Term Highlighting + Inline Correct-to-Glossary
   -------------------------------------------------------------------------- */
const TERM_HAN_CHARS = '\\u3400-\\u9fff\\uf900-\\ufaff\\u{20000}-\\u{323af}';
const TERM_HAN_CLASS = `[${TERM_HAN_CHARS}]`;
const TERM_HAN_CHAR_RE = new RegExp(`^${TERM_HAN_CLASS}$`, 'u');
const TERM_WORD_CLASS = '[\\p{L}\\p{N}_]';
const TERM_WORD_CHAR_RE = /^[\p{L}\p{N}_]$/u;

function escapeTermRegExp(str) {
  return String(str || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function termNeedsBoundary(ch) {
  return Boolean(ch) && TERM_WORD_CHAR_RE.test(ch) && !TERM_HAN_CHAR_RE.test(ch);
}

function buildHighlightTermPattern(word) {
  const chars = Array.from(word);
  const left = termNeedsBoundary(chars[0])
    ? `(?:(?<!${TERM_WORD_CLASS})|(?<=${TERM_HAN_CLASS}))`
    : '';
  const right = termNeedsBoundary(chars[chars.length - 1])
    ? `(?:(?!${TERM_WORD_CLASS})|(?=${TERM_HAN_CLASS}))`
    : '';
  return `${left}${escapeTermRegExp(word)}${right}`;
}

function getSavedGlossaryTerms() {
  const seen = new Set();
  const terms = [];
  const pushTerm = (raw) => {
    const cleaned = String(raw || '').trim();
    if (!cleaned) return;
    const key = cleaned.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    terms.push(cleaned);
  };
  if (Array.isArray(state.glossary.hotwords)) {
    state.glossary.hotwords.forEach(pushTerm);
  }
  if (Array.isArray(state.glossary.replacements)) {
    state.glossary.replacements.forEach((r) => {
      if (r && r.right) pushTerm(r.right);
    });
  }
  terms.sort((a, b) => b.length - a.length);
  return terms;
}

function isTermInGlossary(term) {
  const target = String(term || '').trim().toLowerCase();
  if (!target) return false;
  return getSavedGlossaryTerms().some((t) => t.toLowerCase() === target);
}

function measureDesiredCompactHeight() {
  if (!el.compactWindow) return COMPACT_BASE_HEIGHT;
  const scrollHeight = Math.ceil(el.compactWindow.scrollHeight);
  const rectHeight = Math.ceil(el.compactWindow.getBoundingClientRect().height);
  const childSum = Array.from(el.compactWindow.children).reduce((acc, child) => {
    if (!child || child.hidden) return acc;
    const cs = window.getComputedStyle ? window.getComputedStyle(child) : null;
    if (cs && cs.display === 'none') return acc;
    const mt = cs ? parseFloat(cs.marginTop) || 0 : 0;
    const mb = cs ? parseFloat(cs.marginBottom) || 0 : 0;
    const h = Math.max(child.scrollHeight || 0, Math.ceil(child.getBoundingClientRect().height));
    return acc + h + mt + mb;
  }, 0);
  const contentHeight = Math.max(scrollHeight, rectHeight, Math.ceil(childSum));
  if (isMockMode()) {
    return Math.max(COMPACT_BASE_HEIGHT, contentHeight + 12);
  }
  const dpr = Math.max(1, Number(window.devicePixelRatio) || 1);
  const measuredChrome = window.outerHeight > window.innerHeight ? window.outerHeight - window.innerHeight : 0;
  const chromeCss = measuredChrome > 0 && measuredChrome <= 96 ? measuredChrome : 46;
  return Math.max(
    Math.ceil(COMPACT_BASE_HEIGHT * dpr),
    Math.ceil((contentHeight + chromeCss + 18) * dpr),
  );
}

function updateCompactMockMeta(width, height) {
  if (!el.compactMockMeta) return;
  const w = Math.round(Number(width) || state.windowSize.width || COMPACT_DEFAULT_WIDTH);
  const h = Math.round(Number(height) || state.windowSize.height || COMPACT_BASE_HEIGHT);
  el.compactMockMeta.textContent = `MOCK · compact (${w}×${h})`;
}

function scheduleCompactAutoResize(force = false) {
  if (state.windowMode !== 'compact') return;
  if (force) {
    pendingCompactResizeForce = true;
  }
  if (compactResizeTimer) {
    clearTimeout(compactResizeTimer);
  }
  const delayMs = pendingCompactResizeForce ? 16 : 60;
  compactResizeTimer = setTimeout(async () => {
    const shouldForce = pendingCompactResizeForce;
    pendingCompactResizeForce = false;
    compactResizeTimer = null;
    if (state.windowMode !== 'compact') return;
    const desiredHeight = measureDesiredCompactHeight();
    if (!shouldForce && Math.abs(desiredHeight - lastRequestedCompactHeight) < 4) {
      return;
    }
    lastRequestedCompactHeight = desiredHeight;
    try {
      const res = await resizeWindow(desiredHeight);
      if (res && Number.isFinite(Number(res.height))) {
        const appliedHeight = Number(res.height);
        const appliedWidth = Number.isFinite(Number(res.width))
          ? Number(res.width)
          : state.windowSize.width;
        state.windowSize = { width: appliedWidth, height: appliedHeight };
        updateCompactMockMeta(appliedWidth, appliedHeight);
        if (el.compactHeightCapHint) {
          el.compactHeightCapHint.hidden = appliedHeight >= desiredHeight - 12;
        }
      }
    } catch {
      // Graceful fallback: never block UI if backend resize endpoint is unavailable
    }
  }, delayMs);
}

function requestCompactAutoResize(force = true) {
  if (state.windowMode !== 'compact') return;
  if (typeof window.requestAnimationFrame === 'function') {
    requestAnimationFrame(() => scheduleCompactAutoResize(force));
  } else {
    scheduleCompactAutoResize(force);
  }
}

function setupCompactResizeObserver() {
  if (compactResizeObserver || typeof ResizeObserver === 'undefined' || !el.compactWindow) {
    return;
  }
  compactResizeObserver = new ResizeObserver(() => {
    if (state.windowMode === 'compact') {
      scheduleCompactAutoResize(false);
    }
  });
  compactResizeObserver.observe(el.compactWindow);
}

function renderCompactAddTermButton() {
  if (!el.compactAddTermBtn || !el.compactAddTermLabel) return;
  if (state.busy.addSelectedTerm) {
    el.compactAddTermBtn.dataset.state = 'saving';
    el.compactAddTermBtn.disabled = true;
    el.compactAddTermLabel.textContent = '入库中…';
    el.compactAddTermBtn.title = '正在保存术语并热重载…';
    return;
  }

  el.compactAddTermBtn.disabled = false;
  const term = state.selectedTranscriptTerm;
  if (!term) {
    el.compactAddTermBtn.dataset.state = state.inlineEditor.open ? 'editing' : 'idle';
    el.compactAddTermLabel.textContent = '+ 术语';
    el.compactAddTermBtn.title = '划选下方文字可原地改正或存为术语，也可直接点击新增';
    return;
  }

  const shortTerm = term.length > 12 ? `${term.slice(0, 12)}…` : term;
  if (isTermInGlossary(term)) {
    el.compactAddTermBtn.dataset.state = state.inlineEditor.open ? 'editing' : 'saved';
    el.compactAddTermLabel.textContent = `改正：“${shortTerm}”`;
    el.compactAddTermBtn.title = `“${term}”已在术语库中，点击可原地改正`;
  } else {
    el.compactAddTermBtn.dataset.state = 'ready';
    el.compactAddTermLabel.textContent = `+ 术语：“${shortTerm}”`;
    el.compactAddTermBtn.title = `点击将“${term}”存为术语或原地改正`;
  }
}

function isNodeInsideTranscript(node) {
  if (!node || !el.compactTranscriptContent) return false;
  return node === el.compactTranscriptContent || el.compactTranscriptContent.contains(node);
}

function cleanSelectedTerm(raw) {
  const normalized = String(raw || '').replace(/[\r\n]+/g, ' ').trim();
  const cleaned = normalized.replace(
    /^[\s"'`“”‘’「」『』《》()（）\[\]【】.,;:!?，。；：！？、]+|[\s"'`“”‘’「」『』《》()（）\[\]【】.,;:!?，。；：！？、]+$/g,
    '',
  );
  if (!cleaned || cleaned.length > 60) return '';
  return cleaned;
}

function extractTranscriptSelection() {
  if (
    !el.compactTranscriptContent ||
    el.compactTranscriptContent.classList.contains('is-empty')
  ) {
    return '';
  }
  const sel = window.getSelection ? window.getSelection() : null;
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) {
    return '';
  }

  let range = null;
  try {
    range = sel.getRangeAt(0);
  } catch {
    return '';
  }
  if (!range || range.collapsed) {
    return '';
  }

  // Strictly validate Range containment so plain text, single <span>, and cross-<span>
  // selections inside the transcript container are captured accurately in WebView2.
  const startInside = isNodeInsideTranscript(range.startContainer);
  const endInside = isNodeInsideTranscript(range.endContainer);
  const ancestorInside = isNodeInsideTranscript(range.commonAncestorContainer);
  if (!startInside || !endInside || !ancestorInside) {
    return '';
  }

  const raw = range.toString() || sel.toString();
  return cleanSelectedTerm(raw);
}

function isFocusInsideInlineTermControls() {
  const active = document.activeElement;
  if (!active) return false;
  if (el.compactAddTermBtn && (active === el.compactAddTermBtn || el.compactAddTermBtn.contains(active))) {
    return true;
  }
  if (el.compactInlineEditor && (active === el.compactInlineEditor || el.compactInlineEditor.contains(active))) {
    return true;
  }
  return false;
}

function syncTranscriptSelection(options = {}) {
  if (!el.compactTranscriptContent || state.windowMode !== 'compact') return;
  const extracted = extractTranscriptSelection();
  if (extracted) {
    if (state.selectedTranscriptTerm !== extracted) {
      state.selectedTranscriptTerm = extracted;
      renderCompactAddTermButton();
    }
    return;
  }

  if (options.preserveIfEmpty || state.inlineEditor.open || isFocusInsideInlineTermControls()) {
    return;
  }

  if (state.selectedTranscriptTerm) {
    state.selectedTranscriptTerm = '';
    renderCompactAddTermButton();
  }
}

function renderCompactTranscript() {
  if (!el.compactTranscriptContent) return;
  const text = getActiveTranscriptText();
  const status = state.voice.status || 'idle';

  if (el.compactTranscriptLabel) {
    if (status === 'recording') {
      el.compactTranscriptLabel.textContent = '实时同步转录';
    } else if (status === 'transcribing') {
      el.compactTranscriptLabel.textContent = '离线识别中…';
    } else if ((status === 'pasted' || status === 'idle') && text) {
      el.compactTranscriptLabel.textContent = '已上屏内容（划词可改正或加术语）';
    } else if (status === 'error' && text) {
      el.compactTranscriptLabel.textContent = '已保留识别文本';
    } else {
      el.compactTranscriptLabel.textContent = '实时转录';
    }
  }

  if (el.compactCopyBtn) {
    el.compactCopyBtn.hidden = !text;
  }

  if (el.compactSourceBadge) {
    const sourceMeta = getSourceBadgeMeta(getActiveTranscriptSource());
    if (sourceMeta) {
      el.compactSourceBadge.className = `source-badge source-badge-compact source-badge-${sourceMeta.tone}`;
      el.compactSourceBadge.textContent = sourceMeta.label;
      el.compactSourceBadge.title = sourceMeta.title;
      el.compactSourceBadge.hidden = false;
    } else {
      el.compactSourceBadge.className = 'source-badge source-badge-compact';
      el.compactSourceBadge.textContent = '';
      el.compactSourceBadge.title = '';
      el.compactSourceBadge.hidden = true;
    }
  }

  const terms = getSavedGlossaryTerms();
  const renderKey = `${text}\0${terms.join('\u0001')}\0${state.justAddedTerm}`;
  if (renderKey === lastRenderedTranscriptKey) {
    return;
  }
  lastRenderedTranscriptKey = renderKey;

  el.compactTranscriptContent.replaceChildren();
  if (!text) {
    el.compactTranscriptContent.classList.add('is-empty');
    el.compactTranscriptContent.textContent =
      '点击上方录音条开始说话，转录文字将实时同步显示在此；鼠标划选任意词后点击右上角「+ 术语」，可原地改正错词或一键入库。';
    if (el.compactTermCountBadge) {
      el.compactTermCountBadge.hidden = true;
      el.compactTermCountBadge.textContent = '';
    }
    if (el.compactHeightCapHint) {
      el.compactHeightCapHint.hidden = true;
    }
    state.selectedTranscriptTerm = '';
    renderCompactAddTermButton();
    requestCompactAutoResize(true);
    return;
  }

  el.compactTranscriptContent.classList.remove('is-empty');
  let matchedCount = 0;

  if (terms.length === 0) {
    el.compactTranscriptContent.textContent = text;
  } else {
    const pattern = new RegExp(terms.map(buildHighlightTermPattern).join('|'), 'giu');
    const frag = document.createDocumentFragment();
    let cursor = 0;
    let match;
    const justAddedLower = state.justAddedTerm ? state.justAddedTerm.toLowerCase() : '';

    while ((match = pattern.exec(text)) !== null) {
      const start = match.index;
      const value = match[0];
      if (!value) {
        pattern.lastIndex += 1;
        continue;
      }
      if (start > cursor) {
        frag.appendChild(document.createTextNode(text.slice(cursor, start)));
      }
      const span = document.createElement('span');
      span.className = 'transcript-term';
      if (justAddedLower && value.toLowerCase() === justAddedLower) {
        span.classList.add('is-just-added');
      }
      span.title = '已在术语库';
      span.textContent = value;
      frag.appendChild(span);
      matchedCount += 1;
      cursor = start + value.length;
    }

    if (cursor < text.length) {
      frag.appendChild(document.createTextNode(text.slice(cursor)));
    }
    el.compactTranscriptContent.appendChild(frag);
  }

  if (el.compactTermCountBadge) {
    if (matchedCount > 0) {
      el.compactTermCountBadge.hidden = false;
      el.compactTermCountBadge.textContent = `已高亮 ${matchedCount} 处术语`;
    } else {
      el.compactTermCountBadge.hidden = true;
      el.compactTermCountBadge.textContent = '';
    }
  }

  renderCompactAddTermButton();
  requestCompactAutoResize(true);
}

function upsertHotword(hotwords, term) {
  const cleaned = String(term || '').trim();
  if (!cleaned) return hotwords;
  const lower = cleaned.toLowerCase();
  const idx = hotwords.findIndex((w) => String(w || '').trim().toLowerCase() === lower);
  if (idx >= 0) {
    hotwords[idx] = cleaned;
  } else {
    hotwords.push(cleaned);
  }
  return hotwords;
}

function upsertReplacementRule(replacements, origWord, newWord) {
  const wrongTerm = String(origWord || '').trim();
  const rightTerm = String(newWord || '').trim();
  if (!wrongTerm || !rightTerm || wrongTerm === rightTerm) return replacements;

  const hasAsciiLetter = /[A-Za-z]/.test(wrongTerm);
  const wrongKey = hasAsciiLetter ? wrongTerm.toLowerCase() : wrongTerm;
  const matchesWrong = (candidate, ruleCaseInsensitive) => {
    const trimmed = String(candidate || '').trim();
    if (!trimmed) return false;
    if (ruleCaseInsensitive || hasAsciiLetter) {
      return trimmed.toLowerCase() === wrongKey;
    }
    return trimmed === wrongTerm;
  };

  // Remove stale mapping of the same wrong word pointing to a different right term
  const nextRules = [];
  for (const rule of replacements) {
    if (!rule || !Array.isArray(rule.wrong)) continue;
    const ruleRight = String(rule.right || '').trim();
    if (ruleRight === rightTerm) {
      nextRules.push(rule);
      continue;
    }
    const filteredWrong = rule.wrong.filter((w) => !matchesWrong(w, Boolean(rule.case_insensitive)));
    if (filteredWrong.length > 0) {
      nextRules.push({ ...rule, wrong: filteredWrong });
    }
  }

  const targetRule = nextRules.find((r) => String(r.right || '').trim() === rightTerm);
  if (targetRule) {
    if (hasAsciiLetter) {
      targetRule.case_insensitive = true;
    }
    const alreadyPresent = targetRule.wrong.some((w) =>
      matchesWrong(w, Boolean(targetRule.case_insensitive)),
    );
    if (!alreadyPresent) {
      targetRule.wrong.push(wrongTerm);
    }
  } else {
    nextRules.push({
      wrong: [wrongTerm],
      right: rightTerm,
      case_insensitive: hasAsciiLetter,
    });
  }

  return nextRules;
}

function replaceTranscriptTermInPlace(text, wrongWord, rightWord) {
  const source = String(text || '');
  const from = String(wrongWord || '').trim();
  const to = String(rightWord || '').trim();
  if (!source || !from || !to || from === to) return source;

  const hasAsciiLetter = /[A-Za-z]/.test(from);
  const flags = hasAsciiLetter ? 'giu' : 'gu';
  const boundaryRe = new RegExp(buildHighlightTermPattern(from), flags);
  const boundaryReplaced = source.replace(boundaryRe, () => to);
  if (boundaryReplaced !== source) {
    return boundaryReplaced;
  }
  const plainRe = new RegExp(escapeTermRegExp(from), flags);
  return source.replace(plainRe, () => to);
}

function renderInlineTermEditor() {
  if (!el.compactInlineEditor) return;
  const { open, origWord, error } = state.inlineEditor;
  el.compactInlineEditor.hidden = !open;

  if (el.compactInlineOrig && el.compactInlineOrigPrefix && el.compactInlineOrigText) {
    if (origWord) {
      el.compactInlineOrig.classList.remove('is-fallback');
      el.compactInlineOrigPrefix.hidden = false;
      el.compactInlineOrigText.textContent = origWord;
      el.compactInlineOrig.title = `原词：${origWord}`;
    } else {
      el.compactInlineOrig.classList.add('is-fallback');
      el.compactInlineOrigPrefix.hidden = true;
      el.compactInlineOrigText.textContent = '新术语';
      el.compactInlineOrig.title = '手动新增专业术语';
    }
  }

  const currentVal = el.compactInlineInput ? el.compactInlineInput.value.trim() : '';
  const isCorrection = Boolean(origWord && currentVal && currentVal !== origWord);
  const saving = Boolean(state.busy.addSelectedTerm);

  if (el.compactInlineInput) {
    el.compactInlineInput.disabled = saving;
  }
  if (el.compactInlineCancel) {
    el.compactInlineCancel.disabled = saving;
  }
  if (el.compactInlineSubmit) {
    el.compactInlineSubmit.dataset.mode = isCorrection ? 'correct' : 'save';
    el.compactInlineSubmit.disabled = saving;
    if (saving) {
      el.compactInlineSubmit.replaceChildren();
      const spinner = document.createElement('span');
      spinner.className = 'btn-spinner';
      spinner.setAttribute('aria-hidden', 'true');
      const txt = document.createElement('span');
      txt.textContent = isCorrection ? '入库中…' : '保存中…';
      el.compactInlineSubmit.append(spinner, txt);
    } else {
      el.compactInlineSubmit.textContent = isCorrection ? '改正并入库' : '保存术语';
    }
  }

  if (el.compactInlineError) {
    el.compactInlineError.hidden = !error;
    el.compactInlineError.textContent = error || '';
  }

  renderCompactAddTermButton();
}

function openInlineTermEditor(prefillTerm = '') {
  if (!el.compactInlineEditor) return;
  const origWord = String(prefillTerm || '').trim();
  state.inlineEditor.open = true;
  state.inlineEditor.origWord = origWord;
  state.inlineEditor.error = '';

  if (el.compactInlineInput) {
    el.compactInlineInput.value = origWord;
  }
  renderInlineTermEditor();
  requestCompactAutoResize(true);

  if (el.compactInlineInput) {
    el.compactInlineInput.focus();
    if (origWord) {
      el.compactInlineInput.select();
    }
  }
}

function closeInlineTermEditor() {
  if (!state.inlineEditor.open) return;
  state.inlineEditor.open = false;
  state.inlineEditor.origWord = '';
  state.inlineEditor.error = '';
  if (el.compactInlineInput) {
    el.compactInlineInput.value = '';
  }
  renderInlineTermEditor();
  syncTranscriptSelection();
  requestCompactAutoResize(true);
}

function handleOpenCompactTermEditor() {
  if (state.busy.addSelectedTerm) return;
  syncTranscriptSelection({ preserveIfEmpty: true });
  const selected = state.selectedTranscriptTerm;

  if (state.inlineEditor.open && !selected && !state.inlineEditor.origWord) {
    closeInlineTermEditor();
    return;
  }

  openInlineTermEditor(selected);
}

async function handleSubmitInlineTermEditor() {
  if (state.busy.addSelectedTerm) return;
  const origWord = String(state.inlineEditor.origWord || '').trim();
  const newWord = el.compactInlineInput ? el.compactInlineInput.value.trim() : '';

  if (!newWord) {
    state.inlineEditor.error = '请输入要保存的正确术语';
    renderInlineTermEditor();
    requestCompactAutoResize(true);
    if (el.compactInlineInput) el.compactInlineInput.focus();
    return;
  }

  if (isGlossarySaving()) {
    state.inlineEditor.error = '词典正在保存，请稍候再试';
    renderInlineTermEditor();
    requestCompactAutoResize(true);
    return;
  }

  // Validate existing replacement rules cleanly before PUT /api/glossary
  const cleanedReplacements = [];
  for (let i = 0; i < state.glossary.replacements.length; i++) {
    const r = state.glossary.replacements[i];
    const wrongs = Array.isArray(r.wrong) ? r.wrong.map((w) => w.trim()).filter(Boolean) : [];
    const right = String(r.right || '').trim();
    if (wrongs.length === 0 && !right) continue;
    if (wrongs.length === 0 || !right) {
      state.inlineEditor.error = `第 ${i + 1} 条纠错规则不完整，请先展开词典补全`;
      renderInlineTermEditor();
      requestCompactAutoResize(true);
      return;
    }
    cleanedReplacements.push({
      wrong: wrongs,
      right,
      case_insensitive: Boolean(r.case_insensitive),
    });
  }

  const isCorrection = Boolean(origWord && newWord !== origWord);
  const savedRevision = state.glossaryRevision;
  const payloadHotwords = upsertHotword(state.glossary.hotwords.slice(), newWord);
  let payloadReplacements = JSON.parse(JSON.stringify(cleanedReplacements));
  if (isCorrection) {
    payloadReplacements = upsertReplacementRule(payloadReplacements, origWord, newWord);
  }

  state.inlineEditor.error = '';
  state.busy.addSelectedTerm = true;
  setGlossaryEditingLocked(true);
  renderInlineTermEditor();

  try {
    await saveGlossary({
      hotwords: payloadHotwords,
      replacements: payloadReplacements,
    });

    if (state.glossaryRevision === savedRevision) {
      state.glossary.hotwords = payloadHotwords;
      state.glossary.replacements = payloadReplacements;
      markGlossaryDirty(false);
    } else {
      upsertHotword(state.glossary.hotwords, newWord);
      if (isCorrection) {
        state.glossary.replacements = upsertReplacementRule(
          state.glossary.replacements,
          origWord,
          newWord,
        );
      }
      markGlossaryDirty(true);
    }

    if (isCorrection) {
      if (state.retainedTranscriptText) {
        state.retainedTranscriptText = replaceTranscriptTermInPlace(
          state.retainedTranscriptText,
          origWord,
          newWord,
        );
      }
      if (state.voice.text) {
        state.voice.text = replaceTranscriptTermInPlace(state.voice.text, origWord, newWord);
      }
    }

    state.selectedTranscriptTerm = '';
    state.justAddedTerm = newWord;
    if (justAddedTermTimer) clearTimeout(justAddedTermTimer);
    justAddedTermTimer = setTimeout(() => {
      justAddedTermTimer = null;
      state.justAddedTerm = '';
    }, 900);

    if (window.getSelection) {
      try {
        window.getSelection().removeAllRanges();
      } catch {
        // ignore selection clear errors
      }
    }

    state.inlineEditor.open = false;
    state.inlineEditor.origWord = '';
    state.inlineEditor.error = '';
    if (el.compactInlineInput) {
      el.compactInlineInput.value = '';
    }

    renderHotwords();
    renderRules();
    renderCompactTranscript();
    renderInlineTermEditor();

    if (isCorrection) {
      flashCompactStatus(`✓ 已改正为“${newWord}”并入库`);
      showToast(`已改正为“${newWord}”并同步写入纠错规则`, 'success');
    } else {
      flashCompactStatus(`✓ 已保存术语“${newWord}”并热重载`);
      showToast(`已将“${newWord}”加入术语库并热重载`, 'success');
    }
    requestCompactAutoResize(true);
  } catch (err) {
    const detail = err && err.message ? err.message : '保存失败';
    state.inlineEditor.error = `保存失败：${detail}`;
    flashCompactStatus(`保存术语失败：${detail}`, true);
    showToast(`保存术语失败：${detail}`, 'error');
    requestCompactAutoResize(true);
  } finally {
    state.busy.addSelectedTerm = false;
    setGlossaryEditingLocked(false);
    renderInlineTermEditor();
    if (state.inlineEditor.open && el.compactInlineInput) {
      el.compactInlineInput.focus();
    }
  }
}

function applyWindowModeUI(mode) {
  const normalized = mode === 'expanded' ? 'expanded' : 'compact';
  state.windowMode = normalized;
  const isCompact = normalized === 'compact';

  document.documentElement.classList.toggle('mode-compact', isCompact);
  document.documentElement.classList.toggle('mode-expanded', !isCompact);
  document.body.classList.toggle('mode-compact', isCompact);
  document.body.classList.toggle('mode-expanded', !isCompact);
  document.body.dataset.windowMode = normalized;
  document.title = isCompact ? 'Voice2Text_2' : 'Voice2Text_2 — 专业术语词典与设置';

  if (isCompact) {
    renderCompactVoice();
    renderCompactTranscript();
    renderInlineTermEditor();
    requestCompactAutoResize(true);
  } else if (state.inlineEditor.open) {
    state.inlineEditor.open = false;
    state.inlineEditor.origWord = '';
    state.inlineEditor.error = '';
    if (el.compactInlineInput) el.compactInlineInput.value = '';
    renderInlineTermEditor();
  }
}

function flashCompactStatus(message, isWarning = false) {
  if (compactFlashTimer) {
    clearTimeout(compactFlashTimer);
    compactFlashTimer = null;
  }
  compactFlashText = String(message || '');
  compactFlashIsWarning = Boolean(isWarning);
  renderCompactVoice();
  if (compactFlashText) {
    compactFlashTimer = setTimeout(() => {
      compactFlashTimer = null;
      compactFlashText = '';
      compactFlashIsWarning = false;
      renderCompactVoice();
    }, 1800);
  }
}

async function handleSetWindowMode(targetMode, options = {}) {
  if (state.busy.windowMode) return false;
  const normalized = targetMode === 'expanded' ? 'expanded' : 'compact';
  state.busy.windowMode = true;
  if (el.compactExpandBtn) el.compactExpandBtn.disabled = true;
  if (el.collapseWindowBtn) el.collapseWindowBtn.disabled = true;

  try {
    const res = await setWindowMode(normalized);
    const nextMode = res && (res.mode === 'compact' || res.mode === 'expanded')
      ? res.mode
      : normalized;
    if (res && Number.isFinite(Number(res.width)) && Number.isFinite(Number(res.height))) {
      state.windowSize = { width: Number(res.width), height: Number(res.height) };
    }
    applyWindowModeUI(nextMode);
    if (nextMode === 'expanded' && options.tab) {
      switchTab(options.tab);
    }
    return true;
  } catch (err) {
    // Graceful degradation: always allow switching UI mode even if backend resize endpoint fails
    applyWindowModeUI(normalized);
    if (normalized === 'expanded' && options.tab) {
      switchTab(options.tab);
    }
    const detail = err && err.message ? err.message : '窗口接口不可用';
    if (normalized === 'compact') {
      flashCompactStatus(`窗口尺寸同步失败：${detail}`, true);
    }
    showToast(`窗口尺寸同步失败（${detail}），已切换界面视图`, 'warning');
    return false;
  } finally {
    state.busy.windowMode = false;
    if (el.compactExpandBtn) el.compactExpandBtn.disabled = false;
    if (el.collapseWindowBtn) el.collapseWindowBtn.disabled = false;
  }
}

/* --------------------------------------------------------------------------
   Tabs
   -------------------------------------------------------------------------- */
function switchTab(tabName) {
  el.tabBtns.forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', String(active));
  });
  document.querySelectorAll('.tab-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.id === `panel-${tabName}`);
  });
}

/* --------------------------------------------------------------------------
   Render: Glossary (Hotwords + Replacement Rules)
   -------------------------------------------------------------------------- */
function markGlossaryDirty(dirty) {
  state.glossaryDirty = dirty;
  el.dirtyIndicator.classList.toggle('visible', dirty);
}

function updateGlossaryCounts() {
  const total = state.glossary.hotwords.length + state.glossary.replacements.length;
  el.tabCountGlossary.textContent = String(total);
}

function renderHotwords() {
  el.hotwordPool.replaceChildren();
  const list = state.glossary.hotwords;

  if (list.length === 0) {
    const hint = document.createElement('span');
    hint.className = 'field-help';
    hint.textContent = '暂无热词，请在上方输入专业术语添加。';
    el.hotwordPool.appendChild(hint);
    updateGlossaryCounts();
    return;
  }

  list.forEach((word, idx) => {
    const tag = document.createElement('span');
    tag.className = 'hotword-tag';

    const label = document.createElement('span');
    label.textContent = word;

    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'tag-remove';
    removeBtn.setAttribute('aria-label', `删除热词 ${word}`);
    removeBtn.textContent = '×';
    removeBtn.addEventListener('click', () => {
      if (isGlossarySaving()) return;
      state.glossary.hotwords.splice(idx, 1);
      bumpGlossaryRevision();
      markGlossaryDirty(true);
      renderHotwords();
    });

    tag.append(label, removeBtn);
    el.hotwordPool.appendChild(tag);
  });

  updateGlossaryCounts();
  renderCompactTranscript();
}

function renderRules() {
  el.rulesTbody.replaceChildren();
  const rules = state.glossary.replacements;
  el.rulesEmpty.style.display = rules.length === 0 ? 'flex' : 'none';

  rules.forEach((rule, idx) => {
    const tr = document.createElement('tr');

    // Wrong terms input
    const tdWrong = document.createElement('td');
    tdWrong.className = 'col-wrong';
    const wrongInput = document.createElement('input');
    wrongInput.type = 'text';
    wrongInput.className = 'input cell-input';
    wrongInput.placeholder = '例如：奥卡, 欧卡';
    wrongInput.value = Array.isArray(rule.wrong) ? rule.wrong.join(', ') : '';
    wrongInput.addEventListener('input', () => {
      if (isGlossarySaving()) return;
      rule.wrong = splitWrongTerms(wrongInput.value);
      bumpGlossaryRevision();
      markGlossaryDirty(true);
    });
    tdWrong.appendChild(wrongInput);

    // Right term input
    const tdRight = document.createElement('td');
    tdRight.className = 'col-right';
    const rightInput = document.createElement('input');
    rightInput.type = 'text';
    rightInput.className = 'input cell-input mono';
    rightInput.placeholder = '例如：Orca';
    rightInput.value = rule.right || '';
    rightInput.addEventListener('input', () => {
      if (isGlossarySaving()) return;
      rule.right = rightInput.value.trim();
      bumpGlossaryRevision();
      markGlossaryDirty(true);
    });
    tdRight.appendChild(rightInput);

    // Case insensitive switch
    const tdCase = document.createElement('td');
    tdCase.className = 'col-case';
    const label = document.createElement('label');
    label.className = 'switch';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = Boolean(rule.case_insensitive);
    checkbox.addEventListener('change', () => {
      if (isGlossarySaving()) {
        checkbox.checked = Boolean(rule.case_insensitive);
        return;
      }
      rule.case_insensitive = checkbox.checked;
      bumpGlossaryRevision();
      markGlossaryDirty(true);
    });
    const track = document.createElement('span');
    track.className = 'switch-track';
    label.append(checkbox, track);
    tdCase.appendChild(label);

    // Actions
    const tdAct = document.createElement('td');
    tdAct.className = 'col-act';
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn btn-danger-ghost btn-sm';
    delBtn.textContent = '删除';
    delBtn.addEventListener('click', () => {
      if (isGlossarySaving()) return;
      state.glossary.replacements.splice(idx, 1);
      bumpGlossaryRevision();
      markGlossaryDirty(true);
      renderRules();
    });
    tdAct.appendChild(delBtn);

    tr.append(tdWrong, tdRight, tdCase, tdAct);
    el.rulesTbody.appendChild(tr);
  });

  updateGlossaryCounts();
  renderCompactTranscript();
}

function handleAddHotwords(rawValue) {
  if (isGlossarySaving()) {
    showToast('词典正在保存，请稍候再添加热词', 'warning');
    return;
  }
  const candidates = splitWrongTerms(rawValue);
  if (candidates.length === 0) return;

  const existingLower = new Set(state.glossary.hotwords.map((w) => w.toLowerCase()));
  let addedCount = 0;
  let dupCount = 0;

  for (const term of candidates) {
    if (existingLower.has(term.toLowerCase())) {
      dupCount++;
    } else {
      state.glossary.hotwords.push(term);
      existingLower.add(term.toLowerCase());
      addedCount++;
    }
  }

  el.hotwordInput.value = '';
  if (addedCount > 0) {
    bumpGlossaryRevision();
    markGlossaryDirty(true);
    renderHotwords();
    showToast(
      dupCount > 0 ? `已添加 ${addedCount} 个热词（跳过 ${dupCount} 个重复项）` : `已添加 ${addedCount} 个热词`,
      'success',
    );
  } else if (dupCount > 0) {
    showToast('热词已存在，已自动去重', 'warning');
  }
}

async function handleSaveGlossary() {
  if (isGlossarySaving()) return;

  // Validate non-empty rules
  const cleanedReplacements = [];
  for (let i = 0; i < state.glossary.replacements.length; i++) {
    const r = state.glossary.replacements[i];
    const wrongs = Array.isArray(r.wrong) ? r.wrong.map((w) => w.trim()).filter(Boolean) : [];
    const right = String(r.right || '').trim();
    if (wrongs.length === 0 && !right) continue; // skip completely blank row
    if (wrongs.length === 0 || !right) {
      showToast(`第 ${i + 1} 条纠错规则不完整，请补全错词与正确专业词`, 'warning');
      return;
    }
    cleanedReplacements.push({
      wrong: wrongs,
      right,
      case_insensitive: Boolean(r.case_insensitive),
    });
  }

  const savedRevision = state.glossaryRevision;
  const payloadHotwords = state.glossary.hotwords.slice();
  const payloadReplacements = JSON.parse(JSON.stringify(cleanedReplacements));

  state.busy.saveGlossary = true;
  setGlossaryEditingLocked(true);
  setBtnLoading(el.saveGlossaryBtn, true, '保存并热重载中…', '保存并热重载');

  try {
    const res = await saveGlossary({
      hotwords: payloadHotwords,
      replacements: payloadReplacements,
    });
    if (state.glossaryRevision === savedRevision) {
      state.glossary.hotwords = payloadHotwords;
      state.glossary.replacements = payloadReplacements;
      markGlossaryDirty(false);
      renderHotwords();
      renderRules();
    } else {
      // Defensive guard: never overwrite newer drafts if mutated concurrently
      markGlossaryDirty(true);
    }
    showToast(
      `词典已保存并热重载：${res.hotword_count} 个热词，${res.rule_count} 条规则`,
      'success',
    );
  } catch (err) {
    showToast(`保存失败：${err.message}`, 'error');
  } finally {
    state.busy.saveGlossary = false;
    setGlossaryEditingLocked(false);
    setBtnLoading(el.saveGlossaryBtn, false, '保存并热重载中…', '保存并热重载');
  }
}

/* --------------------------------------------------------------------------
   V7 Multi-File Offline Document Term Extraction (POST /api/glossary/extract-files)
   -------------------------------------------------------------------------- */
const MAX_EXTRACT_FILES = 20;
const MAX_EXTRACT_FILE_BYTES = 25 * 1024 * 1024;
const EXTRACT_SAMPLE_DOCS = [
  {
    name: '定位算法笔记.md',
    content: '在最新定位模块中，使用 Kalman 滤波（「卡尔曼滤波」）融合 UWB 与 LD600-I 测距数据，解决多径漂移问题。',
  },
  {
    name: 'desktop_architecture.txt',
    content: '桌面端基于 pywebview 与 WebView2 封装，离线语音识别支持 Faster-Whisper 与 SenseVoice-Small，项目代号《巴别塔》并接入 Orca 工作流。',
  },
  {
    name: 'diagram.png',
    content: '',
    type: 'image/png',
  },
];

function formatFileSize(bytes) {
  const n = Math.max(0, Number(bytes) || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function getFileKey(file) {
  return `${file.name}\0${file.size}\0${file.lastModified || 0}`;
}

function renderExtractFiles() {
  if (!el.extractFileList || !el.extractFileItems) return;
  const files = state.extract.files;
  el.extractFileItems.replaceChildren();

  if (files.length === 0) {
    el.extractFileList.hidden = true;
    if (el.extractFileCount) el.extractFileCount.textContent = '已选 0 个文件';
    return;
  }

  el.extractFileList.hidden = false;
  if (el.extractFileCount) {
    el.extractFileCount.textContent = `已选 ${files.length} / ${MAX_EXTRACT_FILES} 个文件`;
  }

  files.forEach((file, idx) => {
    const chip = document.createElement('span');
    chip.className = 'extract-file-chip';

    const nameSpan = document.createElement('span');
    nameSpan.className = 'extract-file-name';
    nameSpan.textContent = file.name;
    nameSpan.title = file.name;

    const sizeSpan = document.createElement('span');
    sizeSpan.className = 'extract-file-size';
    sizeSpan.textContent = formatFileSize(file.size);

    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'tag-remove';
    removeBtn.setAttribute('aria-label', `移除文件 ${file.name}`);
    removeBtn.textContent = '×';
    removeBtn.addEventListener('click', () => {
      if (state.busy.extractTerms) return;
      state.extract.files.splice(idx, 1);
      renderExtractFiles();
    });

    chip.append(nameSpan, sizeSpan, removeBtn);
    el.extractFileItems.appendChild(chip);
  });
}

function appendExtractFiles(fileList) {
  const incoming = Array.from(fileList || []).filter(Boolean);
  if (incoming.length === 0) return;

  const existingKeys = new Set(state.extract.files.map(getFileKey));
  let added = 0;
  let dupCount = 0;
  let oversized = 0;
  let capped = 0;

  for (const file of incoming) {
    if (state.extract.files.length >= MAX_EXTRACT_FILES) {
      capped += 1;
      continue;
    }
    if (file.size > MAX_EXTRACT_FILE_BYTES) {
      oversized += 1;
      continue;
    }
    const key = getFileKey(file);
    if (existingKeys.has(key)) {
      dupCount += 1;
      continue;
    }
    existingKeys.add(key);
    state.extract.files.push(file);
    added += 1;
  }

  renderExtractFiles();
  if (added > 0) {
    setExtractFeedback('');
  }

  const notes = [];
  if (oversized > 0) notes.push(`跳过 ${oversized} 个超过 25 MiB 的文件`);
  if (capped > 0) notes.push(`单次最多 ${MAX_EXTRACT_FILES} 个文件，已忽略超出部分`);
  if (dupCount > 0 && added === 0 && notes.length === 0) notes.push('所选文件已在列表中');

  if (notes.length > 0) {
    showToast(notes.join('；'), 'warning');
  } else if (added > 0) {
    showToast(`已添加 ${added} 个文件，点击「一键提取术语」开始离线解析`, 'info');
  }
}

function clearExtractFiles() {
  state.extract.files = [];
  state.extract.candidates = [];
  state.extract.existingSkipped = [];
  state.extract.selected = new Set();
  if (el.extractFileInput) el.extractFileInput.value = '';
  setExtractFeedback('');
  renderExtractFiles();
  renderExtractCandidates();
}

function loadMockSampleFiles() {
  const sampleFiles = EXTRACT_SAMPLE_DOCS.map((doc) => {
    try {
      return new File([doc.content], doc.name, {
        type: doc.type || 'text/plain;charset=utf-8',
        lastModified: Date.now(),
      });
    } catch {
      const blob = new Blob([doc.content], { type: doc.type || 'text/plain;charset=utf-8' });
      blob.name = doc.name;
      return blob;
    }
  });
  appendExtractFiles(sampleFiles);
}

function setExtractFeedback(message, tone = 'info') {
  if (!el.extractFeedback) return;
  if (!message) {
    el.extractFeedback.hidden = true;
    el.extractFeedback.textContent = '';
    el.extractFeedback.className = 'extract-feedback';
    return;
  }
  el.extractFeedback.hidden = false;
  el.extractFeedback.className = `extract-feedback ${tone}`;
  el.extractFeedback.textContent = message;
}

function renderExtractCandidates() {
  if (!el.extractResults || !el.extractCandidatesPool) return;
  const { candidates, existingSkipped, selected } = state.extract;

  if (candidates.length === 0) {
    el.extractResults.hidden = true;
    el.extractCandidatesPool.replaceChildren();
    return;
  }

  el.extractResults.hidden = false;
  const selectedCount = selected.size;
  if (el.extractSummary) {
    el.extractSummary.textContent = `提取到 ${candidates.length} 个候选术语 · 已选 ${selectedCount} 个`;
  }

  if (el.extractSkippedBadge) {
    if (existingSkipped.length > 0) {
      el.extractSkippedBadge.hidden = false;
      el.extractSkippedBadge.textContent = `已跳过 ${existingSkipped.length} 个已有热词`;
      el.extractSkippedBadge.title = `已在热词池中：${existingSkipped.join('、')}`;
    } else {
      el.extractSkippedBadge.hidden = true;
      el.extractSkippedBadge.textContent = '';
      el.extractSkippedBadge.title = '';
    }
  }

  el.extractCandidatesPool.replaceChildren();
  const locked = isGlossarySaving();
  candidates.forEach((term) => {
    const isSelected = selected.has(term);
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = `extract-chip${isSelected ? ' selected' : ''}`;
    chip.setAttribute('aria-pressed', String(isSelected));
    chip.disabled = locked;

    const check = document.createElement('span');
    check.className = 'extract-chip-check';
    check.setAttribute('aria-hidden', 'true');
    check.textContent = isSelected ? '✓' : '';

    const label = document.createElement('span');
    label.textContent = term;

    chip.append(check, label);
    chip.addEventListener('click', () => {
      if (isGlossarySaving()) return;
      if (state.extract.selected.has(term)) {
        state.extract.selected.delete(term);
      } else {
        state.extract.selected.add(term);
      }
      renderExtractCandidates();
    });
    el.extractCandidatesPool.appendChild(chip);
  });

  if (el.extractSelectAllBtn) {
    el.extractSelectAllBtn.disabled = locked || selectedCount === candidates.length;
  }
  if (el.extractClearSelectionBtn) {
    el.extractClearSelectionBtn.disabled = locked || selectedCount === 0;
  }
  if (el.extractApplyBtn && !state.busy.applyExtracted) {
    el.extractApplyBtn.disabled = locked || selectedCount === 0;
    el.extractApplyBtn.textContent =
      selectedCount > 0 ? `批量加入热词池并保存 (${selectedCount})` : '批量加入热词池并保存';
  }
}

async function handleExtractTerms() {
  if (state.busy.extractTerms) return;
  const files = state.extract.files.slice();
  if (files.length === 0) {
    state.extract.candidates = [];
    state.extract.existingSkipped = [];
    state.extract.selected = new Set();
    renderExtractCandidates();
    setExtractFeedback('请先拖入多个文件或点击「选择多个文件」，再点击「一键提取术语」。', 'warning');
    return;
  }

  state.busy.extractTerms = true;
  setExtractFeedback('');
  setBtnLoading(el.extractTermsBtn, true, '离线提取中…', '一键提取术语');

  try {
    const res = await extractGlossaryFiles(files);
    const rawCandidates = res && Array.isArray(res.candidates) ? res.candidates : [];
    const backendSkipped = res && Array.isArray(res.existing_skipped) ? res.existing_skipped : [];
    const processedFiles = res && Array.isArray(res.processed_files) ? res.processed_files : [];
    const skippedFiles = res && Array.isArray(res.skipped_files) ? res.skipped_files : [];

    // Filter against local hotwords too (handles unsaved local hotwords cleanly)
    const localExistingLower = new Set(
      state.glossary.hotwords.map((w) => String(w || '').trim().toLowerCase()),
    );
    const skippedSet = new Set(backendSkipped.map((w) => String(w || '').trim()).filter(Boolean));
    const skippedLower = new Set(Array.from(skippedSet).map((w) => w.toLowerCase()));
    const freshCandidates = [];
    const seenCandidateLower = new Set();

    for (const item of rawCandidates) {
      const term = String(item || '').trim();
      if (!term) continue;
      const lower = term.toLowerCase();
      if (localExistingLower.has(lower)) {
        if (!skippedLower.has(lower)) {
          skippedSet.add(term);
          skippedLower.add(lower);
        }
        continue;
      }
      if (!seenCandidateLower.has(lower)) {
        seenCandidateLower.add(lower);
        freshCandidates.push(term);
      }
    }

    const existingSkipped = Array.from(skippedSet);
    state.extract.candidates = freshCandidates;
    state.extract.existingSkipped = existingSkipped;
    state.extract.selected = new Set(freshCandidates);

    const fileSummaryParts = [];
    if (processedFiles.length > 0) {
      fileSummaryParts.push(`已解析 ${processedFiles.length} 个文件（${processedFiles.join('、')}）`);
    }
    if (skippedFiles.length > 0) {
      fileSummaryParts.push(`已跳过 ${skippedFiles.length} 个非文本/无法解析文件（${skippedFiles.join('、')}）`);
    }
    const fileSummaryText = fileSummaryParts.join('；');

    if (freshCandidates.length === 0) {
      renderExtractCandidates();
      if (existingSkipped.length > 0) {
        const preview = existingSkipped.slice(0, 6).join('、');
        const suffix = existingSkipped.length > 6 ? ' 等' : '';
        const prefix = fileSummaryText ? `${fileSummaryText}。` : '';
        setExtractFeedback(
          `${prefix}未发现新的候选术语：提取到的 ${existingSkipped.length} 个词均已在热词池中（${preview}${suffix}）。`,
          skippedFiles.length > 0 ? 'warning' : 'info',
        );
      } else {
        const prefix = fileSummaryText ? `${fileSummaryText}。` : '';
        setExtractFeedback(
          `${prefix}未从所选文件中提取到新的专业术语，建议选择包含英文缩写、型号编码或中文专业词的文档。`,
          skippedFiles.length > 0 ? 'warning' : 'info',
        );
      }
    } else {
      setExtractFeedback(
        fileSummaryText,
        skippedFiles.length > 0 ? 'warning' : 'info',
      );
      renderExtractCandidates();
    }
  } catch (err) {
    state.extract.candidates = [];
    state.extract.existingSkipped = [];
    state.extract.selected = new Set();
    renderExtractCandidates();
    const msg = err && err.message ? err.message : '离线术语提取接口异常';
    setExtractFeedback(`提取失败：${msg}`, 'danger');
    showToast(`提取术语失败：${msg}`, 'error');
  } finally {
    state.busy.extractTerms = false;
    setBtnLoading(el.extractTermsBtn, false, '离线提取中…', '一键提取术语');
  }
}

async function handleApplyExtractedTerms() {
  if (isGlossarySaving()) {
    showToast('词典正在保存，请稍候再试', 'warning');
    return;
  }
  const chosen = state.extract.candidates.filter((t) => state.extract.selected.has(t));
  if (chosen.length === 0) {
    showToast('请先勾选至少一个候选术语', 'warning');
    return;
  }

  // Validate existing replacement rules cleanly before PUT /api/glossary
  const cleanedReplacements = [];
  for (let i = 0; i < state.glossary.replacements.length; i++) {
    const r = state.glossary.replacements[i];
    const wrongs = Array.isArray(r.wrong) ? r.wrong.map((w) => w.trim()).filter(Boolean) : [];
    const right = String(r.right || '').trim();
    if (wrongs.length === 0 && !right) continue;
    if (wrongs.length === 0 || !right) {
      showToast(`第 ${i + 1} 条纠错规则不完整，请先补全或删除后再批量保存`, 'warning');
      return;
    }
    cleanedReplacements.push({
      wrong: wrongs,
      right,
      case_insensitive: Boolean(r.case_insensitive),
    });
  }

  const payloadHotwords = state.glossary.hotwords.slice();
  const existingLower = new Set(payloadHotwords.map((w) => String(w || '').trim().toLowerCase()));
  const addedTerms = [];
  for (const term of chosen) {
    const lower = term.toLowerCase();
    if (!existingLower.has(lower)) {
      payloadHotwords.push(term);
      existingLower.add(lower);
      addedTerms.push(term);
    }
  }

  if (addedTerms.length === 0) {
    showToast('所选术语均已在热词池中', 'info');
    return;
  }

  const savedRevision = state.glossaryRevision;
  const payloadReplacements = JSON.parse(JSON.stringify(cleanedReplacements));

  state.busy.applyExtracted = true;
  setGlossaryEditingLocked(true);
  setBtnLoading(el.extractApplyBtn, true, '加入并保存中…', '批量加入热词池并保存');

  try {
    const res = await saveGlossary({
      hotwords: payloadHotwords,
      replacements: payloadReplacements,
    });
    if (state.glossaryRevision === savedRevision) {
      state.glossary.hotwords = payloadHotwords;
      state.glossary.replacements = payloadReplacements;
      markGlossaryDirty(false);
    } else {
      const currentLower = new Set(state.glossary.hotwords.map((w) => w.toLowerCase()));
      addedTerms.forEach((t) => {
        if (!currentLower.has(t.toLowerCase())) {
          state.glossary.hotwords.push(t);
          currentLower.add(t.toLowerCase());
        }
      });
      markGlossaryDirty(true);
    }

    renderHotwords();
    renderRules();

    const addedLower = new Set(addedTerms.map((t) => t.toLowerCase()));
    state.extract.candidates = state.extract.candidates.filter((t) => !addedLower.has(t.toLowerCase()));
    state.extract.existingSkipped = Array.from(new Set([...state.extract.existingSkipped, ...addedTerms]));
    addedTerms.forEach((t) => state.extract.selected.delete(t));
    renderExtractCandidates();

    if (state.extract.candidates.length === 0) {
      setExtractFeedback(
        `已批量加入 ${addedTerms.length} 个专业术语并自动保存热重载（当前热词总数：${res.hotword_count}）。`,
        'info',
      );
    }
    showToast(
      `已批量加入 ${addedTerms.length} 个热词并保存热重载（共 ${res.hotword_count} 个热词）`,
      'success',
    );
  } catch (err) {
    showToast(`批量加入并保存失败：${err.message}`, 'error');
  } finally {
    state.busy.applyExtracted = false;
    setGlossaryEditingLocked(false);
    setBtnLoading(el.extractApplyBtn, false, '加入并保存中…', '批量加入热词池并保存');
    renderExtractCandidates();
  }
}

/* --------------------------------------------------------------------------
   Render: History
   -------------------------------------------------------------------------- */
function renderHistory() {
  el.historyList.replaceChildren();
  const q = state.historySearch.trim().toLowerCase();
  const filtered = state.history.filter((item) => {
    if (!q) return true;
    return (
      (item.text || '').toLowerCase().includes(q) ||
      (item.raw_text || '').toLowerCase().includes(q)
    );
  });

  el.tabCountHistory.textContent = String(state.history.length);
  el.historyEmpty.style.display = filtered.length === 0 ? 'flex' : 'none';

  filtered.forEach((item) => {
    const card = document.createElement('article');
    card.className = 'history-item';

    // Meta row
    const meta = document.createElement('div');
    meta.className = 'history-meta';

    const metaLeft = document.createElement('div');
    metaLeft.className = 'history-meta-left';

    const timeSpan = document.createElement('span');
    timeSpan.className = 'mono tabular-nums';
    timeSpan.textContent = formatTime(item.timestamp);

    const durSpan = document.createElement('span');
    durSpan.className = 'tab-count tabular-nums';
    durSpan.textContent = `时长 ${formatDurationSec(item.duration_ms)}`;

    metaLeft.append(timeSpan, durSpan);

    const sourceMeta = getSourceBadgeMeta(item.source);
    if (sourceMeta) {
      const sourceSpan = document.createElement('span');
      sourceSpan.className = `source-badge source-badge-${sourceMeta.tone}`;
      sourceSpan.textContent = sourceMeta.label;
      sourceSpan.title = sourceMeta.title;
      metaLeft.appendChild(sourceSpan);
    }

    const hits = Array.isArray(item.corrections_applied) ? item.corrections_applied : [];
    if (hits.length > 0) {
      const hitSpan = document.createElement('span');
      hitSpan.className = 'status-pill ready';
      hitSpan.style.padding = '2px 8px';
      hitSpan.textContent = `纠错 ${hits.length} 处`;
      metaLeft.appendChild(hitSpan);
    }

    const actions = document.createElement('div');
    actions.className = 'section-actions';

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btn btn-sm';
    copyBtn.textContent = '复制';
    copyBtn.addEventListener('click', async () => {
      const ok = await copyTextToClipboard(item.text || '');
      if (ok) {
        showToast('已复制到剪贴板', 'success');
      } else {
        showToast('复制失败，请手动选中文本复制', 'warning');
      }
    });

    const addDictBtn = document.createElement('button');
    addDictBtn.type = 'button';
    addDictBtn.className = 'btn btn-sm btn-ghost';
    addDictBtn.textContent = '+ 加入词典';
    addDictBtn.addEventListener('click', () => {
      const selected = (window.getSelection()?.toString() || '').trim();
      openQuickAddModal(selected || (item.raw_text || '').slice(0, 12));
    });

    actions.append(copyBtn, addDictBtn);
    meta.append(metaLeft, actions);

    // Corrected text
    const textP = document.createElement('p');
    textP.className = 'history-text';
    textP.textContent = item.text || '';

    card.append(meta, textP);

    // Raw text comparison if modified
    if (item.raw_text && item.raw_text !== item.text) {
      const rawP = document.createElement('p');
      rawP.className = 'history-raw';
      rawP.textContent = `原识别：${item.raw_text}`;
      card.appendChild(rawP);
    }

    // Correction chips
    if (hits.length > 0) {
      const footer = document.createElement('div');
      footer.className = 'history-footer';
      const list = document.createElement('div');
      list.className = 'applied-list';

      hits.forEach((h) => {
        const badge = document.createElement('span');
        badge.className = 'applied-badge';
        const from = document.createElement('span');
        from.textContent = h.from;
        const arrow = document.createElement('span');
        arrow.textContent = '→';
        const to = document.createElement('span');
        to.className = 'to';
        to.textContent = h.to;
        badge.append(from, arrow, to);
        list.appendChild(badge);
      });

      footer.appendChild(list);
      card.appendChild(footer);
    }

    el.historyList.appendChild(card);
  });
}

async function handleRefreshHistory() {
  if (state.busy.refreshHistory) return;
  state.busy.refreshHistory = true;
  setBtnLoading(el.refreshHistoryBtn, true, '刷新中…', '刷新');

  try {
    state.history = await getHistory(30);
    renderHistory();
  } catch (err) {
    showToast(`刷新历史记录失败：${err.message}`, 'error');
  } finally {
    state.busy.refreshHistory = false;
    setBtnLoading(el.refreshHistoryBtn, false, '刷新中…', '刷新');
  }
}

/* --------------------------------------------------------------------------
   Quick-Add Modal (History -> Glossary)
   -------------------------------------------------------------------------- */
function openQuickAddModal(prefillWrong = '') {
  el.qaWrong.value = prefillWrong;
  el.qaRight.value = '';
  el.qaCase.checked = true;
  el.qaModal.classList.add('open');
  el.qaRight.focus();
}

function closeQuickAddModal() {
  el.qaModal.classList.remove('open');
}

async function handleConfirmQuickAdd() {
  if (isGlossarySaving()) {
    showToast('词典正在保存，请稍候再试', 'warning');
    return;
  }
  const wrongs = splitWrongTerms(el.qaWrong.value);
  const right = el.qaRight.value.trim();
  if (wrongs.length === 0 || !right) {
    showToast('请填写误听错词与正确专业词', 'warning');
    return;
  }

  const savedRevision = state.glossaryRevision;
  state.busy.quickAdd = true;
  setGlossaryEditingLocked(true);
  setBtnLoading(el.qaConfirm, true, '保存中…', '加入并热重载');

  try {
    // Deep-clone current glossary into a candidate copy; only commit local UI state after PUT succeeds
    const candidate = JSON.parse(JSON.stringify(state.glossary));
    const hasHotword = candidate.hotwords.some((w) => w.toLowerCase() === right.toLowerCase());
    if (!hasHotword) {
      candidate.hotwords.push(right);
    }

    const caseInsensitive = Boolean(el.qaCase.checked);
    const normalizedWrongsKey = wrongs.slice().sort().join('\u0000');
    const alreadyExists = candidate.replacements.some(
      (r) =>
        r.right === right &&
        Boolean(r.case_insensitive) === caseInsensitive &&
        Array.isArray(r.wrong) &&
        r.wrong.slice().sort().join('\u0000') === normalizedWrongsKey,
    );

    if (!alreadyExists) {
      candidate.replacements.push({
        wrong: wrongs,
        right,
        case_insensitive: caseInsensitive,
      });
    }

    await saveGlossary(candidate);
    if (state.glossaryRevision === savedRevision) {
      state.glossary = candidate;
      markGlossaryDirty(false);
    } else {
      // Defensive merge: preserve concurrent edits while incorporating the quick-added entry
      if (!state.glossary.hotwords.some((w) => w.toLowerCase() === right.toLowerCase())) {
        state.glossary.hotwords.push(right);
      }
      if (!alreadyExists) {
        state.glossary.replacements.push({
          wrong: wrongs,
          right,
          case_insensitive: caseInsensitive,
        });
      }
      markGlossaryDirty(true);
    }
    renderHotwords();
    renderRules();
    closeQuickAddModal();
    showToast(`已新增纠错规则：${wrongs.join(' / ')} → ${right}`, 'success');
  } catch (err) {
    showToast(`加入词典失败：${err.message}`, 'error');
  } finally {
    state.busy.quickAdd = false;
    setGlossaryEditingLocked(false);
    setBtnLoading(el.qaConfirm, false, '保存中…', '加入并热重载');
  }
}

/* --------------------------------------------------------------------------
   Render: Settings, Devices & Runtime Status
   -------------------------------------------------------------------------- */
const PRIMARY_ENGINE = 'paraformer_zh';

function formatEngineLabel(engine) {
  if (engine === 'mock') return 'Mock 演示引擎';
  if (!engine || engine === PRIMARY_ENGINE) return 'Paraformer-zh';
  return engine;
}

function getParaformerRuntimeStatus() {
  const rt = state.runtime || null;
  const enginesMap = rt && rt.engines && typeof rt.engines === 'object' ? rt.engines : null;
  const rtParaformer =
    enginesMap && enginesMap.paraformer_zh && typeof enginesMap.paraformer_zh === 'object'
      ? enginesMap.paraformer_zh
      : null;
  const modelInfo = getModelInfo(PRIMARY_ENGINE);

  const ready =
    rtParaformer && typeof rtParaformer.ready === 'boolean'
      ? rtParaformer.ready
      : rt && typeof rt.model_ready === 'boolean'
        ? rt.model_ready
        : modelInfo && typeof modelInfo.ready === 'boolean'
          ? modelInfo.ready
          : Boolean(state.settings.model_ready);

  const punctReady =
    rtParaformer && typeof rtParaformer.punct_ready === 'boolean'
      ? rtParaformer.punct_ready
      : rt && typeof rt.punct_ready === 'boolean'
        ? rt.punct_ready
        : modelInfo && typeof modelInfo.punct_ready === 'boolean'
          ? modelInfo.punct_ready
          : false;

  return { ready, punctReady };
}

function buildFallbackRuntime() {
  const s = state.settings;
  const engine = s.stt_engine === 'mock' ? 'mock' : PRIMARY_ENGINE;
  const modelInfo = getModelInfo(PRIMARY_ENGINE);
  const ready = modelInfo ? Boolean(modelInfo.ready) : Boolean(s.model_ready);
  const punctReady = modelInfo ? Boolean(modelInfo.punct_ready) : ready;
  return {
    stt_engine: engine,
    model_ready: ready,
    punct_ready: punctReady,
    model_dir: 'models/paraformer-zh',
    active_device: 'cpu',
    engines: {
      paraformer_zh: {
        ready,
        punct_ready: punctReady,
        device: 'cpu',
      },
    },
    download_hint: 'python scripts/download_model.py paraformer-zh',
  };
}

function compactEngineLabel(engine) {
  if (engine === 'mock') return 'Mock · CPU';
  return 'Paraformer · CPU';
}

/* --------------------------------------------------------------------------
   Single-Engine Model Status Card & Inline Download Progress
   -------------------------------------------------------------------------- */
const MODEL_DEFAULTS = {
  paraformer_zh: {
    name: 'Paraformer-zh + CT-Transformer 离线标点',
    approx_size_label: '~280 MB',
    approx_bytes: 294000000,
  },
};

function getModelInfo(engine = PRIMARY_ENGINE) {
  const list = Array.isArray(state.models) ? state.models : [];
  const found = list.find((m) => m && m.engine === engine);
  if (found) return found;
  const fallback = MODEL_DEFAULTS[engine] || MODEL_DEFAULTS[PRIMARY_ENGINE];
  return {
    engine: engine || PRIMARY_ENGINE,
    name: fallback.name,
    ready: Boolean(state.settings.model_ready),
    punct_ready: Boolean(state.settings.model_ready),
    approx_size_label: fallback.approx_size_label,
    approx_bytes: fallback.approx_bytes,
  };
}

function isActiveDownloadStatus(status) {
  return status === 'downloading' || status === 'verifying';
}

function formatBytesHuman(bytes) {
  const n = Math.max(0, Number(bytes) || 0);
  const GB = 1024 * 1024 * 1024;
  const MB = 1024 * 1024;
  if (n >= GB) {
    return `${(n / GB).toFixed(1)} GB`;
  }
  const mb = n / MB;
  return mb >= 100 ? `${Math.round(mb)} MB` : `${mb.toFixed(1)} MB`;
}

function formatSpeedHuman(bps) {
  const n = Math.max(0, Number(bps) || 0);
  if (n <= 0) return '';
  const MB = 1024 * 1024;
  const KB = 1024;
  if (n >= MB) {
    return `${(n / MB).toFixed(1)} MB/s`;
  }
  if (n >= KB) {
    return `${Math.round(n / KB)} KB/s`;
  }
  return `${Math.round(n)} B/s`;
}

function formatDownloadProgressText(dl, modelInfo) {
  if (!dl) return '准备下载…';
  if (dl.status === 'verifying') {
    return '正在校验文件完整性…';
  }
  const pct = Math.max(0, Math.min(100, Number(dl.percent) || 0));
  const totalBytes = Number(dl.total_bytes) > 0
    ? Number(dl.total_bytes)
    : Number(modelInfo && modelInfo.approx_bytes) || 0;
  const downloadedBytes = Math.max(0, Number(dl.downloaded_bytes) || 0);
  const sizePart = totalBytes > 0
    ? ` · ${formatBytesHuman(downloadedBytes)} / ${formatBytesHuman(totalBytes)}`
    : '';
  const speedStr = formatSpeedHuman(dl.speed_bps);
  const speedPart = speedStr ? ` · ${speedStr}` : '';
  return `正在下载 ${pct.toFixed(1)}%${sizePart}${speedPart}`;
}

function syncModelsPayload(payload) {
  if (!payload || typeof payload !== 'object') return;
  if (Array.isArray(payload.models) && payload.models.length > 0) {
    state.models = payload.models.map((m) => ({ ...m }));
  }
  if (payload.download && typeof payload.download === 'object') {
    state.modelDownload = { ...state.modelDownload, ...payload.download };
  }
}

function renderEngineStatusCard() {
  if (!el.engineStatusCard) return;
  const { ready: asrReady, punctReady } = getParaformerRuntimeStatus();
  const modelInfo = getModelInfo(PRIMARY_ENGINE);
  const dl = state.modelDownload || {};
  const isDownloading =
    isActiveDownloadStatus(dl.status) && (!dl.engine || dl.engine === PRIMARY_ENGINE);
  const isMissing = !asrReady && !isDownloading;
  const needsDownload = (!asrReady || !punctReady) && !isDownloading;
  const sizeLabel =
    (modelInfo && modelInfo.approx_size_label) ||
    MODEL_DEFAULTS[PRIMARY_ENGINE].approx_size_label;

  el.engineStatusCard.classList.toggle('is-ready', asrReady && !isDownloading);
  el.engineStatusCard.classList.toggle('is-missing', isMissing);
  el.engineStatusCard.classList.toggle('is-downloading', isDownloading);

  if (el.engineAsrBadge) {
    if (isDownloading) {
      el.engineAsrBadge.className = 'engine-badge info engine-status-badge';
      el.engineAsrBadge.textContent = dl.status === 'verifying' ? '校验中' : '下载中';
    } else if (asrReady) {
      el.engineAsrBadge.className = 'engine-badge engine-status-badge';
      el.engineAsrBadge.textContent = '已就绪';
    } else {
      el.engineAsrBadge.className = 'engine-badge muted engine-status-badge';
      el.engineAsrBadge.textContent = '未下载';
    }
  }

  if (el.enginePunctBadge) {
    if (isDownloading || (!asrReady && !punctReady)) {
      el.enginePunctBadge.hidden = true;
    } else if (punctReady) {
      el.enginePunctBadge.hidden = false;
      el.enginePunctBadge.className = 'engine-badge engine-status-badge';
      el.enginePunctBadge.textContent = '标点已就绪';
    } else {
      el.enginePunctBadge.hidden = false;
      el.enginePunctBadge.className = 'engine-badge muted engine-status-badge';
      el.enginePunctBadge.textContent = '标点未下载';
    }
  }

  if (el.engineDownloadAction) {
    el.engineDownloadAction.hidden = !needsDownload;
  }
  if (el.engineDownloadBtnText) {
    el.engineDownloadBtnText.textContent = asrReady
      ? '补齐离线标点模型'
      : `一键下载离线模型（${sizeLabel}）`;
  }
  if (el.engineDownloadHintNote) {
    el.engineDownloadHintNote.textContent = asrReady
      ? '识别模型已就绪，下载 CT-Transformer 后即可自动恢复中英标点'
      : '含 Paraformer-zh 识别模型与 CT-Transformer 离线标点模型';
  }

  if (isDownloading) {
    const pct = Math.max(0, Math.min(100, Number(dl.percent) || 0));
    if (el.engineProgressFill) {
      el.engineProgressFill.style.width = `${pct}%`;
    }
    if (el.engineProgressText) {
      el.engineProgressText.textContent = formatDownloadProgressText(dl, modelInfo);
    }
    if (el.engineDownloadCancel) {
      el.engineDownloadCancel.disabled = Boolean(modelDownloadCancelling);
    }
  }
}

function stopModelDownloadPolling() {
  if (modelDownloadPollTimer) {
    clearInterval(modelDownloadPollTimer);
    modelDownloadPollTimer = null;
  }
  modelDownloadPollInFlight = false;
}

async function pollModelDownloadOnce() {
  if (modelDownloadPollInFlight) return;
  modelDownloadPollInFlight = true;
  try {
    const status = await getModelDownloadStatus();
    if (!status || typeof status !== 'object') return;
    state.modelDownload = { ...state.modelDownload, ...status };

    if (isActiveDownloadStatus(status.status)) {
      renderEngineStatusCard();
      return;
    }

    stopModelDownloadPolling();

    if (status.status === 'completed') {
      const [modelsData, rt] = await Promise.all([
        getModels().catch(() => null),
        getRuntime().catch(() => null),
      ]);
      if (modelsData) {
        syncModelsPayload(modelsData);
      } else {
        const entry = getModelInfo(PRIMARY_ENGINE);
        if (entry) {
          entry.ready = true;
          entry.punct_ready = true;
        }
      }
      if (rt) {
        state.runtime = rt;
        if (typeof rt.model_ready === 'boolean') {
          state.settings.model_ready = rt.model_ready;
          lastSavedSettings.model_ready = rt.model_ready;
        }
      }
      renderSettings();
      showToast('离线模型已下载并就绪', 'success');
    } else if (status.status === 'cancelled') {
      const [modelsData, rt] = await Promise.all([
        getModels().catch(() => null),
        getRuntime().catch(() => null),
      ]);
      if (modelsData) syncModelsPayload(modelsData);
      if (rt) state.runtime = rt;
      renderRuntime();
    } else if (status.status === 'error') {
      const modelsData = await getModels().catch(() => null);
      if (modelsData) syncModelsPayload(modelsData);
      renderEngineStatusCard();
      const errMsg = status.error || '请检查网络连接后重试';
      showToast(`模型下载失败：${errMsg}`, 'error');
    } else {
      renderEngineStatusCard();
    }
  } catch {
    // Keep polling silently on transient local fetch hiccup
  } finally {
    modelDownloadPollInFlight = false;
  }
}

function startModelDownloadPolling() {
  if (modelDownloadPollTimer) return;
  modelDownloadPollTimer = setInterval(() => {
    pollModelDownloadOnce();
  }, 500);
}

async function handleStartParaformerDownload() {
  const dl = state.modelDownload || {};
  if (isActiveDownloadStatus(dl.status)) {
    return;
  }

  const modelInfo = getModelInfo(PRIMARY_ENGINE);
  try {
    const res = await startModelDownload(PRIMARY_ENGINE);
    if (res && res.already_ready) {
      const [modelsData, rt] = await Promise.all([
        getModels().catch(() => null),
        getRuntime().catch(() => null),
      ]);
      if (modelsData) syncModelsPayload(modelsData);
      if (rt) state.runtime = rt;
      renderSettings();
      showToast('离线模型已就绪', 'success');
      return;
    }
    state.modelDownload = {
      status: 'downloading',
      engine: PRIMARY_ENGINE,
      downloaded_bytes: 0,
      total_bytes: Number(modelInfo && modelInfo.approx_bytes) || 0,
      percent: 0,
      speed_bps: 0,
      current_file: '',
      error: null,
      ...(res && res.download ? res.download : {}),
    };
    renderEngineStatusCard();
    startModelDownloadPolling();
  } catch (err) {
    const detail = err && err.message ? err.message : '无法启动下载';
    showToast(`启动模型下载失败：${detail}`, 'error');
  }
}

async function handleCancelModelDownload(e) {
  if (e) {
    e.stopPropagation();
    e.preventDefault();
  }
  if (modelDownloadCancelling) return;
  modelDownloadCancelling = true;
  renderEngineStatusCard();
  try {
    stopModelDownloadPolling();
    const res = await cancelModelDownload();
    if (res && typeof res === 'object') {
      state.modelDownload = { ...state.modelDownload, ...res, status: 'cancelled' };
    } else {
      state.modelDownload = { ...state.modelDownload, status: 'cancelled', speed_bps: 0 };
    }
    const [modelsData, rt] = await Promise.all([
      getModels().catch(() => null),
      getRuntime().catch(() => null),
    ]);
    if (modelsData) syncModelsPayload(modelsData);
    if (rt) state.runtime = rt;
    showToast('已取消模型下载', 'info');
  } catch (err) {
    const detail = err && err.message ? err.message : '取消失败';
    showToast(`取消下载失败：${detail}`, 'error');
  } finally {
    modelDownloadCancelling = false;
    renderRuntime();
  }
}

function renderRuntime() {
  const rt = state.runtime || buildFallbackRuntime();
  const { ready: modelReady } = getParaformerRuntimeStatus();
  const engine = rt.stt_engine === 'mock' ? 'mock' : PRIMARY_ENGINE;
  const activeDevice =
    rt.active_device === null || rt.active_device === undefined || rt.active_device === ''
      ? 'CPU'
      : String(rt.active_device).toUpperCase();

  // 缩小主窗顶栏同步「引擎 · 设备」
  if (el.compactEnginePill) {
    el.compactEnginePill.textContent = compactEngineLabel(engine);
  }

  // Header status pill
  if (modelReady) {
    el.offlinePill.className = 'status-pill ready';
    el.offlineText.textContent = '纯离线就绪';
  } else {
    el.offlinePill.className = 'status-pill warning';
    el.offlineText.textContent = '本地模型缺失';
  }

  // Compact 1-Line Runtime Status Strip
  if (el.runtimeStrip) {
    el.runtimeStrip.classList.toggle('is-ready', modelReady);
    el.runtimeStrip.classList.toggle('is-warning', !modelReady);
  }
  if (el.runtimeStripState) {
    el.runtimeStripState.textContent = modelReady ? '模型就绪' : '本地模型缺失';
  }
  if (el.runtimeStripEngine) {
    el.runtimeStripEngine.textContent = formatEngineLabel(engine);
  }
  if (el.runtimeStripDevice) {
    el.runtimeStripDevice.textContent = activeDevice;
  }

  renderEngineStatusCard();
  renderCompactVoice();
}

function renderDevices() {
  const devices = Array.isArray(state.devices.devices) ? state.devices.devices : [];
  const selectedId =
    state.settings.input_device === null || state.settings.input_device === undefined
      ? ''
      : String(state.settings.input_device);

  el.settingInputDevice.replaceChildren();

  const defaultDev = devices.find((d) => d && d.is_default);
  const defaultOpt = document.createElement('option');
  defaultOpt.value = '';
  defaultOpt.textContent = defaultDev
    ? `跟随系统默认（当前：${defaultDev.name}）`
    : '跟随系统默认';
  el.settingInputDevice.appendChild(defaultOpt);

  let foundSelected = selectedId === '';
  devices.forEach((dev) => {
    if (!dev || dev.id === undefined || dev.id === null) return;
    const idStr = String(dev.id);
    const opt = document.createElement('option');
    opt.value = idStr;
    const rateLabel = dev.sample_rate ? ` · ${dev.sample_rate}Hz` : '';
    opt.textContent = `${dev.name || `设备 ${idStr}`}${rateLabel}`;
    el.settingInputDevice.appendChild(opt);
    if (idStr === selectedId) {
      foundSelected = true;
    }
  });

  if (!foundSelected && selectedId) {
    const missingOpt = document.createElement('option');
    missingOpt.value = selectedId;
    missingOpt.textContent = `设备 ${selectedId}（当前未连接）`;
    el.settingInputDevice.appendChild(missingOpt);
  }

  el.settingInputDevice.value = selectedId;

  if (devices.length === 0) {
    el.deviceHelpText.textContent = '未检测到可用麦克风设备，将自动尝试跟随系统默认输入。';
  } else {
    el.deviceHelpText.textContent = `已检测到 ${devices.length} 个可用音频输入设备，默认跟随系统设置。`;
  }
}

function ensureSelectOption(selectEl, value) {
  if (!value) return;
  if (![...selectEl.options].some((o) => o.value === value)) {
    const opt = document.createElement('option');
    opt.value = value;
    opt.textContent = value;
    selectEl.appendChild(opt);
  }
}

function setCloudPanelOpen(open) {
  state.cloudPanelOpen = Boolean(open);
  if (el.cloudCollapsible) {
    el.cloudCollapsible.classList.toggle('is-open', state.cloudPanelOpen);
  }
  if (el.cloudCollapsibleToggle) {
    el.cloudCollapsibleToggle.setAttribute('aria-expanded', String(state.cloudPanelOpen));
  }
  if (el.cloudCollapsibleBody) {
    el.cloudCollapsibleBody.hidden = !state.cloudPanelOpen;
  }
}

function renderCloudControls() {
  const s = state.settings;
  const enabled = Boolean(s.cloud_enabled);

  if (el.settingCloudEnabled) {
    el.settingCloudEnabled.checked = enabled;
    el.settingCloudEnabled.disabled = false;
  }
  if (el.cloudStatusBadge) {
    if (enabled) {
      el.cloudStatusBadge.className = 'engine-badge info';
      el.cloudStatusBadge.textContent =
        s.cloud_mode === 'stt' ? '已开启 · 云端识别(自动回退)' : '已开启 · 语义校对(自动回退)';
    } else {
      el.cloudStatusBadge.className = 'engine-badge muted';
      el.cloudStatusBadge.textContent = '已关闭 · 纯离线';
    }
  }
  if (el.cloudFieldsGroup) {
    el.cloudFieldsGroup.classList.toggle('is-disabled', !enabled);
  }
  if (el.settingCloudMode) {
    ensureSelectOption(el.settingCloudMode, s.cloud_mode || 'llm_polish');
    el.settingCloudMode.value = s.cloud_mode || 'llm_polish';
    el.settingCloudMode.disabled = !enabled;
  }
  if (el.settingCloudApiBase) {
    if (document.activeElement !== el.settingCloudApiBase && !cloudInputDebounceTimers.cloud_api_base) {
      el.settingCloudApiBase.value = s.cloud_api_base || '';
    }
    el.settingCloudApiBase.disabled = !enabled;
  }
  if (el.settingCloudApiKey) {
    if (document.activeElement !== el.settingCloudApiKey && !cloudInputDebounceTimers.cloud_api_key) {
      el.settingCloudApiKey.value = s.cloud_api_key || '';
    }
    el.settingCloudApiKey.disabled = !enabled;
  }
  if (el.settingCloudModel) {
    if (document.activeElement !== el.settingCloudModel && !cloudInputDebounceTimers.cloud_model) {
      el.settingCloudModel.value = s.cloud_model || '';
    }
    el.settingCloudModel.disabled = !enabled;
  }
  setCloudPanelOpen(state.cloudPanelOpen);
}

function resolveHotkeyDisplayName(key) {
  const normalized = String(key || 'right_alt').trim().toLowerCase();
  if (state.hotkeyLabels[normalized]) {
    return state.hotkeyLabels[normalized];
  }
  return getHotkeyLabel(normalized);
}

function renderHotkeyControl() {
  if (!el.hotkeyRecorder) return;
  const capturing = Boolean(state.busy.captureHotkey);
  const key = String(state.settings.hotkey || 'right_alt').trim();

  el.hotkeyRecorder.classList.toggle('is-capturing', capturing);
  if (el.hotkeyLabelText) {
    el.hotkeyLabelText.textContent = capturing
      ? '请按下键盘或鼠标中键/侧键…（按 Esc 取消）'
      : resolveHotkeyDisplayName(key);
  }
  if (el.hotkeyCodeText) {
    el.hotkeyCodeText.textContent = key;
  }
  if (el.captureHotkeyBtn) {
    el.captureHotkeyBtn.disabled = capturing;
    el.captureHotkeyBtn.textContent = capturing ? '等待按键…' : '修改快捷键';
  }
  if (el.hotkeyModeBtn) {
    const toggle = state.settings.hotkey_mode === 'toggle';
    el.hotkeyModeBtn.disabled = capturing;
    el.hotkeyModeBtn.dataset.mode = toggle ? 'toggle' : 'hold';
    el.hotkeyModeBtn.textContent = toggle ? '点按' : '按住';
    el.hotkeyModeBtn.setAttribute('aria-pressed', String(toggle));
    el.hotkeyModeBtn.title = toggle
      ? '当前：点按模式（按一次开始，再按一次结束）· 点击切换为按住'
      : '当前：按住模式（按住说话，松开结束）· 点击切换为点按';
    el.hotkeyModeBtn.setAttribute(
      'aria-label',
      toggle ? '快捷键模式：点按，点击切换为按住' : '快捷键模式：按住，点击切换为点按'
    );
  }
}

async function handleCaptureHotkey() {
  if (state.busy.captureHotkey) return;
  if (el.captureHotkeyBtn) {
    el.captureHotkeyBtn.blur();
  }
  state.busy.captureHotkey = true;
  renderHotkeyControl();

  try {
    const res = await captureHotkey();
    const status = res && res.status ? String(res.status) : '';
    if (status === 'captured' && res.hotkey) {
      const nextKey = String(res.hotkey).trim();
      if (res.label) {
        state.hotkeyLabels[nextKey.toLowerCase()] = String(res.label).trim();
      }
      state.settings.hotkey = nextKey;
      bumpSettingsRevision();
      renderHotkeyControl();
      queueSettingsAutoSave({ hotkey: nextKey });
      const friendly = resolveHotkeyDisplayName(nextKey);
      showToast(`已录制快捷键：${friendly}，已自动保存`, 'success');
    } else if (status === 'cancelled') {
      showToast('已取消快捷键录制', 'info');
    } else if (status === 'timeout') {
      showToast('等待按键超时，已保持原快捷键', 'warning');
    } else {
      showToast('未捕获到有效按键，已保持原快捷键', 'warning');
    }
  } catch (err) {
    showToast(`快捷键录制失败：${err.message}`, 'error');
  } finally {
    state.busy.captureHotkey = false;
    renderHotkeyControl();
  }
}

function renderSettings() {
  const s = state.settings;

  // V10: 主题以 config/settings.local.yaml 为权威值，仅同步 DOM 与高亮按钮
  applyTheme(s.theme || 'auto');

  renderEngineStatusCard();

  renderHotkeyControl();

  renderDevices();

  if (el.settingMicWarmStandby) {
    el.settingMicWarmStandby.checked = s.mic_warm_standby !== false;
  }

  // V5 Streaming Paste Cadence
  const isStreaming = s.streaming_paste !== false;
  if (el.streamingPastePicker) {
    el.streamingPastePicker.querySelectorAll('.engine-card').forEach((card) => {
      const cardStreaming = card.dataset.streaming === 'true';
      const isActive = cardStreaming === isStreaming;
      card.classList.toggle('active', isActive);
      card.setAttribute('aria-checked', String(isActive));
    });
  }
  if (el.compactModePill) {
    el.compactModePill.textContent = isStreaming ? '停顿分段' : '整句上屏';
  }
  if (el.compactEnginePill) {
    const runtime = state.runtime || {};
    const compactEngine = s.stt_engine === 'mock' || runtime.stt_engine === 'mock' ? 'mock' : PRIMARY_ENGINE;
    el.compactEnginePill.textContent = compactEngineLabel(compactEngine);
  }

  // V5 Optional Cloud Precision Collapsible
  renderCloudControls();

  el.settingLaunchStartup.checked = Boolean(s.launch_on_startup);
  const startupRestricted = isStartupControlRestricted();
  el.settingLaunchStartup.disabled = startupRestricted;
  if (el.startupSwitchLabel) {
    el.startupSwitchLabel.title = startupRestricted ? '仅在应用托管页可用' : '';
  }
  if (el.startupHelpText) {
    el.startupHelpText.textContent = startupRestricted
      ? '仅在应用托管页可用（直开本地文件或跨域调试时已禁用，保存其他设置不受影响）。'
      : '登录系统后自动启动 Voice2Text_2 小窗口（写入当前用户启动项，无需管理员权限）。';
  }

  renderAlwaysOnTop();
  renderRuntime();
}

/* --------------------------------------------------------------------------
   Always-On-Top Toggle (Synced between Compact Pin Icon & Expanded Header)
   -------------------------------------------------------------------------- */
function renderAlwaysOnTop() {
  const pinned = state.settings.always_on_top !== false;
  if (el.alwaysOnTopBtn && el.alwaysOnTopLabel) {
    el.alwaysOnTopBtn.classList.toggle('active', pinned);
    el.alwaysOnTopBtn.setAttribute('aria-pressed', String(pinned));
    el.alwaysOnTopLabel.textContent = pinned ? '悬浮置顶 · 开' : '悬浮置顶 · 关';
  }
  if (el.compactPinBtn) {
    el.compactPinBtn.classList.toggle('active', pinned);
    el.compactPinBtn.setAttribute('aria-pressed', String(pinned));
    el.compactPinBtn.title = pinned ? '窗口置顶：开（点击关闭）' : '窗口置顶：关（点击开启）';
  }
}

async function handleToggleAlwaysOnTop() {
  if (state.busy.togglePin) return;
  const prev = state.settings.always_on_top !== false;
  const next = !prev;

  state.busy.togglePin = true;
  state.settings.always_on_top = next;
  renderAlwaysOnTop();
  if (el.alwaysOnTopBtn) el.alwaysOnTopBtn.disabled = true;
  if (el.compactPinBtn) el.compactPinBtn.disabled = true;

  try {
    const updated = await saveSettings({
      always_on_top: next,
      auto_enter: false,
    });
    if (updated && typeof updated.always_on_top === 'boolean') {
      state.settings.always_on_top = updated.always_on_top;
    } else {
      state.settings.always_on_top = next;
    }
    lastSavedSettings.always_on_top = state.settings.always_on_top;
    renderAlwaysOnTop();
    const label = state.settings.always_on_top ? '已开启窗口悬浮置顶' : '已关闭窗口悬浮置顶';
    if (state.windowMode === 'compact' && state.voice.status === 'idle') {
      flashCompactStatus(state.settings.always_on_top ? '窗口置顶 · 已开启' : '窗口置顶 · 已关闭');
    }
    showToast(label, 'success');
  } catch (err) {
    state.settings.always_on_top = prev;
    renderAlwaysOnTop();
    if (state.windowMode === 'compact') {
      flashCompactStatus(`置顶切换失败：${err.message}`, true);
    }
    showToast(`切换置顶状态失败：${err.message}`, 'error');
  } finally {
    state.busy.togglePin = false;
    if (el.alwaysOnTopBtn) el.alwaysOnTopBtn.disabled = false;
    if (el.compactPinBtn) el.compactPinBtn.disabled = false;
  }
}

/* --------------------------------------------------------------------------
   Compact Click-to-Record Voice Control & SSE Live Updates
   -------------------------------------------------------------------------- */
const COMPACT_WAVE_WEIGHTS = [0.42, 0.72, 0.94, 1.0, 0.92, 0.70, 0.40];

function formatVoiceTimer(ms) {
  const totalSec = Math.max(0, Number(ms) || 0) / 1000;
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  const tenths = Math.floor((totalSec * 10) % 10);
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
}

function updateVoiceWave(level, active) {
  const norm = Math.max(0, Math.min(1, Number(level) || 0));
  const phase = Date.now() / 160;
  el.compactBars.forEach((bar, i) => {
    if (!active) {
      bar.style.transform = 'scaleY(0.2)';
      return;
    }
    const weight = COMPACT_WAVE_WEIGHTS[i % COMPACT_WAVE_WEIGHTS.length];
    const ripple = 0.74 + 0.26 * Math.sin(phase + i * 0.85);
    const scale = Math.max(0.18, Math.min(1, 0.18 + norm * 0.82 * weight * ripple));
    bar.style.transform = `scaleY(${scale.toFixed(3)})`;
  });
}

function stopVoiceTickTimer() {
  if (voiceTickTimer) {
    clearInterval(voiceTickTimer);
    voiceTickTimer = null;
  }
}

function setTimerDisplay(ms) {
  const formatted = formatVoiceTimer(ms);
  if (el.compactTimer) el.compactTimer.textContent = formatted;
}

function syncVoiceTickTimer(status, durationMs) {
  if (status === 'recording') {
    voiceRecordBaseDuration = Math.max(0, Number(durationMs) || 0);
    voiceRecordAnchorMs = Date.now();
    setTimerDisplay(voiceRecordBaseDuration);
    if (!voiceTickTimer) {
      voiceTickTimer = setInterval(() => {
        if (state.voice.status !== 'recording') {
          stopVoiceTickTimer();
          return;
        }
        const elapsed = voiceRecordBaseDuration + (Date.now() - voiceRecordAnchorMs);
        setTimerDisplay(elapsed);
      }, 100);
    }
  } else {
    stopVoiceTickTimer();
    setTimerDisplay(durationMs);
  }
}

function renderCompactVoice() {
  if (!el.compactDock || !el.compactTitle || !el.compactStatusLine) return;
  const status = state.voice.status || 'idle';
  el.compactDock.dataset.status = status;
  if (el.compactWindow) {
    el.compactWindow.dataset.status = status;
  }
  el.compactDock.setAttribute('aria-pressed', String(status === 'recording'));
  el.compactDock.setAttribute('aria-disabled', String(status === 'transcribing'));
  el.compactStatusLine.classList.remove('is-warning');

  if (el.compactModePill) {
    el.compactModePill.textContent = state.settings.streaming_paste !== false ? '停顿分段' : '整句上屏';
  }

  let showBottomRow = false;

  if (status === 'recording') {
    el.compactTitle.textContent = '录音中 · 点击停止';
    if (compactFlashText) {
      el.compactStatusLine.textContent = compactFlashText;
      el.compactStatusLine.title = compactFlashText;
      showBottomRow = true;
    } else {
      el.compactStatusLine.textContent = '';
      el.compactStatusLine.title = '';
    }
  } else if (status === 'transcribing') {
    el.compactTitle.textContent = '离线识别中…';
    const msg = '正在执行离线识别与术语纠错…';
    el.compactStatusLine.textContent = msg;
    el.compactStatusLine.title = msg;
    showBottomRow = true;
  } else if (status === 'pasted') {
    el.compactTitle.textContent = '已上屏 · 点击继续说';
    if (compactFlashText) {
      el.compactStatusLine.textContent = compactFlashText;
      el.compactStatusLine.title = compactFlashText;
      if (compactFlashIsWarning) {
        el.compactStatusLine.classList.add('is-warning');
      }
      showBottomRow = true;
    } else {
      el.compactStatusLine.textContent = '';
      el.compactStatusLine.title = '';
    }
  } else if (status === 'error') {
    el.compactTitle.textContent = '异常 · 点此重试';
    const errText =
      state.voice.error_message || '语音输入异常，请点击重试或点 ⚙ 检查麦克风';
    el.compactStatusLine.textContent = errText;
    el.compactStatusLine.title = errText;
    showBottomRow = true;
  } else {
    el.compactTitle.textContent = '点击说话';
    if (compactFlashText) {
      el.compactStatusLine.textContent = compactFlashText;
      el.compactStatusLine.title = compactFlashText;
      if (compactFlashIsWarning) {
        el.compactStatusLine.classList.add('is-warning');
      }
      showBottomRow = true;
    } else if (state.runtime && state.runtime.model_ready === false) {
      const warnMsg = '本地模型缺失 · 点 ⚙ 查看运行状态';
      el.compactStatusLine.textContent = warnMsg;
      el.compactStatusLine.title = warnMsg;
      el.compactStatusLine.classList.add('is-warning');
      showBottomRow = true;
    } else {
      el.compactStatusLine.textContent = '';
      el.compactStatusLine.title = '';
    }
  }

  if (el.compactBottomRow) {
    el.compactBottomRow.hidden = !showBottomRow;
  }

  renderCompactTranscript();
}

function applyVoiceState(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return;
  const prevStatus = state.voice.status;
  const rawStatus = String(snapshot.status || 'idle');
  const status = ['idle', 'recording', 'transcribing', 'pasted', 'error'].includes(rawStatus)
    ? rawStatus
    : 'idle';

  state.voice = {
    status,
    level: Number(snapshot.level) || 0,
    duration_ms: Number(snapshot.duration_ms) || 0,
    text: typeof snapshot.text === 'string' ? snapshot.text : '',
    raw_text: typeof snapshot.raw_text === 'string' ? snapshot.raw_text : '',
    corrections_applied: Array.isArray(snapshot.corrections_applied) ? snapshot.corrections_applied : [],
    source: typeof snapshot.source === 'string' && snapshot.source.trim() ? snapshot.source.trim() : null,
    error_code: snapshot.error_code ? String(snapshot.error_code) : null,
    error_message: snapshot.error_message ? String(snapshot.error_message) : null,
    timestamp: Number(snapshot.timestamp) || Date.now(),
  };

  // Keep the latest transcript and its source visible after pasted -> idle so the user can select terms anytime.
  // Clear only when a brand-new recording session starts.
  if (status === 'recording' && prevStatus !== 'recording') {
    state.retainedTranscriptText = state.voice.text.trim();
    state.retainedTranscriptSource = state.voice.source;
    if (state.inlineEditor.open) {
      closeInlineTermEditor();
    }
  } else {
    if (state.voice.text.trim()) {
      state.retainedTranscriptText = state.voice.text.trim();
    }
    if (state.voice.source) {
      state.retainedTranscriptSource = state.voice.source;
    }
  }

  // Core Antigravity interaction: turn window soft green while recording,
  // and immediately restore original background the instant recording stops.
  document.body.classList.toggle('is-recording', status === 'recording');

  updateVoiceWave(state.voice.level, status === 'recording');
  syncVoiceTickTimer(status, state.voice.duration_ms);

  if (status === 'pasted') {
    // Refresh history silently when a fresh pasted result arrives
    if (
      state.voice.timestamp !== lastPastedTimestamp &&
      (prevStatus === 'recording' || prevStatus === 'transcribing')
    ) {
      lastPastedTimestamp = state.voice.timestamp;
      getHistory(30)
        .then((items) => {
          if (Array.isArray(items)) {
            state.history = items;
            renderHistory();
          }
        })
        .catch(() => {
          // ignore background history sync failure
        });
    }
  }

  renderCompactVoice();
}

async function handleToggleRecording() {
  if (state.busy.toggleRecord || state.voice.status === 'transcribing') return;
  state.busy.toggleRecord = true;
  try {
    const snap = await toggleRecording();
    if (snap) {
      applyVoiceState(snap);
    }
  } catch (err) {
    applyVoiceState({
      ...state.voice,
      status: 'error',
      level: 0,
      error_code: 'REQUEST_FAILED',
      error_message: err && err.message ? err.message : '触发录音接口失败，请确认本地后端已运行。',
      timestamp: Date.now(),
    });
  } finally {
    state.busy.toggleRecord = false;
  }
}

async function handleCancelRecording() {
  if (state.busy.toggleRecord || state.voice.status !== 'recording') return;
  state.busy.toggleRecord = true;
  try {
    const snap = await cancelRecording();
    if (snap) {
      applyVoiceState(snap);
    }
    showToast('已取消本次录音', 'info');
  } catch (err) {
    showToast(`取消录音失败：${err.message}`, 'error');
  } finally {
    state.busy.toggleRecord = false;
  }
}

function syncDraftSettingsFromDom() {
  state.settings.input_device = el.settingInputDevice.value ? el.settingInputDevice.value : null;
  if (el.settingMicWarmStandby) {
    state.settings.mic_warm_standby = Boolean(el.settingMicWarmStandby.checked);
  }
  if (!isStartupControlRestricted()) {
    state.settings.launch_on_startup = Boolean(el.settingLaunchStartup.checked);
  }
  if (el.settingCloudEnabled) {
    state.settings.cloud_enabled = Boolean(el.settingCloudEnabled.checked);
  }
  if (el.settingCloudMode) {
    state.settings.cloud_mode = el.settingCloudMode.value || 'llm_polish';
  }
  if (el.settingCloudApiBase) {
    state.settings.cloud_api_base = el.settingCloudApiBase.value.trim();
  }
  if (el.settingCloudApiKey) {
    state.settings.cloud_api_key = el.settingCloudApiKey.value.trim();
  }
  if (el.settingCloudModel) {
    state.settings.cloud_model = el.settingCloudModel.value.trim();
  }
}

async function handleRefreshDevices() {
  if (state.busy.refreshDevices) return;
  state.busy.refreshDevices = true;
  setBtnLoading(el.refreshDevicesBtn, true, '刷新中…', '刷新设备');
  try {
    const data = await getDevices();
    state.devices = {
      default_id: data && data.default_id !== undefined ? data.default_id : null,
      devices: data && Array.isArray(data.devices) ? data.devices : [],
    };
    renderDevices();
    showToast(`麦克风列表已刷新（共 ${state.devices.devices.length} 个设备）`, 'success');
  } catch (err) {
    showToast(`刷新麦克风列表失败：${err.message}`, 'error');
  } finally {
    state.busy.refreshDevices = false;
    setBtnLoading(el.refreshDevicesBtn, false, '刷新中…', '刷新设备');
  }
}

async function handleRefreshRuntime(silent = false) {
  if (state.busy.refreshRuntime) return;
  state.busy.refreshRuntime = true;
  if (!silent) {
    setBtnLoading(el.refreshRuntimeBtn, true, '检测中…', '刷新');
  }
  try {
    const rt = await getRuntime();
    if (rt) {
      state.runtime = rt;
      if (typeof rt.model_ready === 'boolean') {
        state.settings.model_ready = rt.model_ready;
      }
      renderRuntime();
      if (!silent) {
        showToast('运行环境与模型状态已更新', 'success');
      }
    }
  } catch (err) {
    if (!silent) {
      showToast(`获取运行环境状态失败：${err.message}`, 'error');
    }
  } finally {
    state.busy.refreshRuntime = false;
    if (!silent) {
      setBtnLoading(el.refreshRuntimeBtn, false, '检测中…', '刷新');
    }
  }
}

function getActiveCloudTextFieldKey() {
  const active = document.activeElement;
  if (!active) return null;
  if (active === el.settingCloudApiBase) return 'cloud_api_base';
  if (active === el.settingCloudApiKey) return 'cloud_api_key';
  if (active === el.settingCloudModel) return 'cloud_model';
  return null;
}

function setAutosaveStatus(mode) {
  if (autosaveResetTimer) {
    clearTimeout(autosaveResetTimer);
    autosaveResetTimer = null;
  }
  if (!el.settingsAutosaveStatus || !el.settingsAutosaveText) return;
  const normalized = ['idle', 'saving', 'saved', 'error'].includes(mode) ? mode : 'idle';
  el.settingsAutosaveStatus.dataset.state = normalized;
  if (normalized === 'saving') {
    el.settingsAutosaveText.textContent = '保存中…';
  } else if (normalized === 'saved') {
    el.settingsAutosaveText.textContent = '已自动保存';
    autosaveResetTimer = setTimeout(() => {
      autosaveResetTimer = null;
      if (!settingsSaveInFlight && Object.keys(pendingSettingsPatch).length === 0) {
        setAutosaveStatus('idle');
      }
    }, AUTOSAVE_SAVED_RESET_MS);
  } else if (normalized === 'error') {
    el.settingsAutosaveText.textContent = '保存失败';
  } else {
    el.settingsAutosaveText.textContent = '自动保存已开启';
  }
}

function queueSettingsAutoSave(patch) {
  if (!patch || typeof patch !== 'object') return;
  const filtered = {};
  Object.keys(patch).forEach((key) => {
    if (key === 'launch_on_startup' && isStartupControlRestricted()) {
      return;
    }
    filtered[key] = patch[key];
  });
  const keys = Object.keys(filtered);
  if (keys.length === 0) return;

  // Avoid redundant requests when idle and every field already equals the last saved value
  if (!settingsSaveInFlight && Object.keys(pendingSettingsPatch).length === 0) {
    const hasDiff = keys.some((k) => filtered[k] !== lastSavedSettings[k]);
    if (!hasDiff) return;
  }

  Object.assign(pendingSettingsPatch, filtered);
  flushSettingsAutoSaveQueue();
}

async function flushSettingsAutoSaveQueue() {
  if (settingsSaveInFlight) return;
  settingsSaveInFlight = true;
  state.busy.saveSettings = true;

  try {
    while (Object.keys(pendingSettingsPatch).length > 0) {
      const batch = { ...pendingSettingsPatch };
      pendingSettingsPatch = {};

      const changedKeys = Object.keys(batch).filter((k) => batch[k] !== lastSavedSettings[k]);
      if (changedKeys.length === 0) {
        continue;
      }

      const payload = { auto_enter: false };
      changedKeys.forEach((k) => {
        payload[k] = batch[k];
      });
      if (isStartupControlRestricted()) {
        delete payload.launch_on_startup;
      }

      setAutosaveStatus('saving');
      const batchRevision = state.settingsRevision;
      const needsRuntimeRefresh = changedKeys.some(
        (k) => k === 'stt_engine' || k === 'model_size' || k === 'device',
      );

      try {
        const updated = await saveSettings(payload);
        if (updated && typeof updated === 'object') {
          lastSavedSettings = { ...lastSavedSettings, ...updated, auto_enter: false };
          const activeCloudField = getActiveCloudTextFieldKey();
          Object.keys(updated).forEach((k) => {
            if (k === 'auto_enter') return;
            if (Object.prototype.hasOwnProperty.call(pendingSettingsPatch, k)) return;
            if (activeCloudField && k === activeCloudField) return;
            if (cloudInputDebounceTimers[k]) return;
            if (state.settingsRevision === batchRevision || k === 'model_ready') {
              state.settings[k] = updated[k];
            }
          });
          state.settings.auto_enter = false;
        } else {
          changedKeys.forEach((k) => {
            lastSavedSettings[k] = payload[k];
          });
        }

        if (needsRuntimeRefresh) {
          try {
            const rt = await getRuntime();
            if (rt) {
              state.runtime = rt;
              if (typeof rt.model_ready === 'boolean') {
                state.settings.model_ready = rt.model_ready;
                lastSavedSettings.model_ready = rt.model_ready;
              }
            }
          } catch {
            // Keep graceful fallback if runtime endpoint is unavailable
          }
        }

        if (Object.keys(pendingSettingsPatch).length === 0) {
          if (state.settingsRevision === batchRevision) {
            renderSettings();
          } else {
            renderRuntime();
          }
          setAutosaveStatus('saved');
        }
      } catch (err) {
        const detail = err && err.message ? err.message : '未知错误';
        setAutosaveStatus('error');
        showToast(`保存设置失败：${detail}`, 'error');
        break;
      }
    }
  } finally {
    settingsSaveInFlight = false;
    state.busy.saveSettings = false;
    if (Object.keys(pendingSettingsPatch).length > 0) {
      flushSettingsAutoSaveQueue();
    }
  }
}

function bindCloudTextAutoSave(inputEl, fieldKey) {
  if (!inputEl) return;

  const commitField = (immediate) => {
    const trimmed = inputEl.value.trim();
    state.settings[fieldKey] = trimmed;

    if (cloudInputDebounceTimers[fieldKey]) {
      clearTimeout(cloudInputDebounceTimers[fieldKey]);
      cloudInputDebounceTimers[fieldKey] = null;
    }

    if (immediate) {
      const savedVal = lastSavedSettings[fieldKey] ?? '';
      if (trimmed !== savedVal || settingsSaveInFlight) {
        bumpSettingsRevision();
        queueSettingsAutoSave({ [fieldKey]: trimmed });
      }
      return;
    }

    bumpSettingsRevision();
    cloudInputDebounceTimers[fieldKey] = setTimeout(() => {
      cloudInputDebounceTimers[fieldKey] = null;
      const latestVal = inputEl.value.trim();
      state.settings[fieldKey] = latestVal;
      const savedVal = lastSavedSettings[fieldKey] ?? '';
      if (latestVal !== savedVal || settingsSaveInFlight) {
        queueSettingsAutoSave({ [fieldKey]: latestVal });
      }
    }, CLOUD_DEBOUNCE_MS);
  };

  inputEl.addEventListener('input', () => {
    commitField(false);
  });

  inputEl.addEventListener('blur', () => {
    commitField(true);
  });

  inputEl.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      commitField(true);
    }
  });
}

/* --------------------------------------------------------------------------
   Initial Load & Event Wiring
   -------------------------------------------------------------------------- */
async function loadAll() {
  el.errorBanner.style.display = 'none';
  try {
    const [glossary, settings, history, devices, runtime, modelsData] = await Promise.all([
      getGlossary(),
      getSettings(),
      getHistory(30),
      getDevices().catch(() => ({ default_id: null, devices: [] })),
      getRuntime().catch(() => null),
      getModels().catch(() => null),
    ]);
    state.glossary = {
      hotwords: Array.isArray(glossary.hotwords) ? glossary.hotwords : [],
      replacements: Array.isArray(glossary.replacements) ? glossary.replacements : [],
    };
    state.settings = { ...state.settings, ...settings, auto_enter: false };
    lastSavedSettings = { ...state.settings };
    pendingSettingsPatch = {};
    state.cloudPanelOpen = Boolean(state.settings.cloud_enabled);
    state.history = Array.isArray(history) ? history : [];
    state.devices = {
      default_id: devices && devices.default_id !== undefined ? devices.default_id : null,
      devices: devices && Array.isArray(devices.devices) ? devices.devices : [],
    };
    state.runtime = runtime || null;
    if (modelsData) {
      syncModelsPayload(modelsData);
    }
    if (state.runtime && typeof state.runtime.model_ready === 'boolean') {
      state.settings.model_ready = state.runtime.model_ready;
      lastSavedSettings.model_ready = state.runtime.model_ready;
    }

    bumpGlossaryRevision();
    markGlossaryDirty(false);
    setAutosaveStatus('idle');
    renderHotwords();
    renderRules();
    renderHistory();
    renderSettings();
    if (isActiveDownloadStatus(state.modelDownload && state.modelDownload.status)) {
      startModelDownloadPolling();
    }
  } catch (err) {
    el.errorText.textContent = err.message || '无法连接本地后端服务。';
    el.errorBanner.style.display = 'flex';
  }
}

function bindEvents() {
  // V3 Compact Mini Window controls (corner buttons stop propagation so they never trigger recording)
  if (el.compactDock) {
    el.compactDock.addEventListener('click', handleToggleRecording);
    el.compactDock.addEventListener('keydown', (e) => {
      if (e.target !== el.compactDock) return;
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        handleToggleRecording();
      }
    });
  }
  if (el.compactPinBtn) {
    el.compactPinBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      handleToggleAlwaysOnTop();
    });
  }
  if (el.compactExpandBtn) {
    el.compactExpandBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      handleSetWindowMode('expanded');
    });
  }
  if (el.collapseWindowBtn) {
    el.collapseWindowBtn.addEventListener('click', () => {
      handleSetWindowMode('compact');
    });
  }

  // Compact Transcript Selection-to-Glossary (WebView2-safe) & Inline Editor & Copy
  if (el.compactTranscriptContent) {
    el.compactTranscriptContent.addEventListener('mousedown', () => {
      transcriptPointerDown = true;
    });
    el.compactTranscriptContent.addEventListener('mouseup', () => {
      transcriptPointerDown = false;
      syncTranscriptSelection();
    });
    el.compactTranscriptContent.addEventListener('keyup', () => {
      syncTranscriptSelection();
    });
  }
  document.addEventListener('mouseup', () => {
    if (transcriptPointerDown) {
      transcriptPointerDown = false;
      syncTranscriptSelection();
    }
  });
  document.addEventListener('selectionchange', () => {
    syncTranscriptSelection();
  });

  if (el.compactAddTermBtn) {
    // Prevent mousedown from collapsing the user's text selection before click fires
    el.compactAddTermBtn.addEventListener('mousedown', (e) => {
      e.preventDefault();
      syncTranscriptSelection({ preserveIfEmpty: true });
    });
    el.compactAddTermBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      handleOpenCompactTermEditor();
    });
  }

  // Inline editor buttons keep mousedown preventDefault; input does NOT so focus/drag/edit work natively
  if (el.compactInlineSubmit) {
    el.compactInlineSubmit.addEventListener('mousedown', (e) => {
      e.preventDefault();
    });
    el.compactInlineSubmit.addEventListener('click', (e) => {
      e.stopPropagation();
      handleSubmitInlineTermEditor();
    });
  }
  if (el.compactInlineCancel) {
    el.compactInlineCancel.addEventListener('mousedown', (e) => {
      e.preventDefault();
    });
    el.compactInlineCancel.addEventListener('click', (e) => {
      e.stopPropagation();
      closeInlineTermEditor();
    });
  }
  if (el.compactInlineInput) {
    el.compactInlineInput.addEventListener('input', () => {
      if (state.inlineEditor.error) {
        state.inlineEditor.error = '';
        requestCompactAutoResize(true);
      }
      renderInlineTermEditor();
    });
    el.compactInlineInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        handleSubmitInlineTermEditor();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeInlineTermEditor();
      }
    });
  }

  if (el.compactCopyBtn) {
    el.compactCopyBtn.addEventListener('mousedown', (e) => {
      e.preventDefault();
    });
    el.compactCopyBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const ok = await copyTextToClipboard(getActiveTranscriptText());
      if (ok) {
        flashCompactStatus('✓ 已复制转录文字');
        showToast('已复制转录文字到剪贴板', 'success');
      } else {
        flashCompactStatus('复制失败，请手动选中复制', true);
      }
    });
  }

  // Compact Mock-only preview strip (only visible on large browser viewports in ?mock=1)
  if (el.compactMockLongBtn) {
    el.compactMockLongBtn.addEventListener('click', () => {
      mockHelpers.emitMockLongTranscript();
    });
  }
  if (el.compactMockErrMicBtn) {
    el.compactMockErrMicBtn.addEventListener('click', () => {
      mockHelpers.emitMockError('mic_unavailable');
    });
  }
  if (el.compactMockErrWinBtn) {
    el.compactMockErrWinBtn.addEventListener('click', () => {
      mockHelpers.emitMockError('target_closed');
    });
  }
  if (el.compactMockResetBtn) {
    el.compactMockResetBtn.addEventListener('click', () => {
      mockHelpers.resetMockVoiceState();
    });
  }
  if (el.compactMockExpandBtn) {
    el.compactMockExpandBtn.addEventListener('click', () => {
      handleSetWindowMode('expanded');
    });
  }

  // Always-on-top persistent toggle (Expanded Header)
  if (el.alwaysOnTopBtn) {
    el.alwaysOnTopBtn.addEventListener('click', handleToggleAlwaysOnTop);
  }

  // Theme switcher (V10: persisted into config/settings.local.yaml)
  document.querySelectorAll('[data-theme-set]').forEach((btn) => {
    btn.addEventListener('click', () => handleSetTheme(btn.dataset.themeSet));
  });

  // Tabs
  el.tabBtns.forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  // Retry banner
  el.retryLoadBtn.addEventListener('click', loadAll);

  // Hotwords
  el.hotwordForm.addEventListener('submit', (e) => {
    e.preventDefault();
    handleAddHotwords(el.hotwordInput.value);
  });

  // V7 Multi-File Document Term Extractor (Drag-and-Drop + Explorer Multi-Select)
  const triggerFilePicker = () => {
    if (state.busy.extractTerms) return;
    if (el.extractFileInput) el.extractFileInput.click();
  };

  if (el.extractFileInput) {
    el.extractFileInput.addEventListener('change', () => {
      if (el.extractFileInput.files && el.extractFileInput.files.length > 0) {
        appendExtractFiles(el.extractFileInput.files);
      }
      el.extractFileInput.value = '';
    });
  }
  if (el.extractDropzone) {
    el.extractDropzone.addEventListener('click', triggerFilePicker);
    el.extractDropzone.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        triggerFilePicker();
      }
    });
    const setDragOver = (active) => {
      el.extractDropzone.classList.toggle('is-dragover', active);
    };
    ['dragenter', 'dragover'].forEach((evName) => {
      el.extractDropzone.addEventListener(evName, (e) => {
        e.preventDefault();
        e.stopPropagation();
        setDragOver(true);
      });
    });
    ['dragleave', 'dragend'].forEach((evName) => {
      el.extractDropzone.addEventListener(evName, (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (!el.extractDropzone.contains(e.relatedTarget)) {
          setDragOver(false);
        }
      });
    });
    el.extractDropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      e.stopPropagation();
      setDragOver(false);
      if (state.busy.extractTerms) return;
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        appendExtractFiles(e.dataTransfer.files);
      }
    });
  }
  if (el.extractPickBtn) {
    el.extractPickBtn.addEventListener('click', triggerFilePicker);
  }
  if (el.extractAddMoreBtn) {
    el.extractAddMoreBtn.addEventListener('click', triggerFilePicker);
  }
  if (el.extractClearFilesBtn) {
    el.extractClearFilesBtn.addEventListener('click', () => {
      if (state.busy.extractTerms) return;
      clearExtractFiles();
    });
  }
  if (el.extractSampleBtn) {
    el.extractSampleBtn.addEventListener('click', () => {
      if (state.busy.extractTerms) return;
      loadMockSampleFiles();
    });
  }
  if (el.extractTermsBtn) {
    el.extractTermsBtn.addEventListener('click', handleExtractTerms);
  }
  if (el.extractSelectAllBtn) {
    el.extractSelectAllBtn.addEventListener('click', () => {
      if (isGlossarySaving()) return;
      state.extract.selected = new Set(state.extract.candidates);
      renderExtractCandidates();
    });
  }
  if (el.extractClearSelectionBtn) {
    el.extractClearSelectionBtn.addEventListener('click', () => {
      if (isGlossarySaving()) return;
      state.extract.selected = new Set();
      renderExtractCandidates();
    });
  }
  if (el.extractApplyBtn) {
    el.extractApplyBtn.addEventListener('click', handleApplyExtractedTerms);
  }

  // Rules
  el.addRuleBtn.addEventListener('click', () => {
    if (isGlossarySaving()) return;
    state.glossary.replacements.push({ wrong: [], right: '', case_insensitive: true });
    bumpGlossaryRevision();
    markGlossaryDirty(true);
    renderRules();
    const lastInput = el.rulesTbody.querySelector('tr:last-child input');
    if (lastInput) lastInput.focus();
  });
  el.saveGlossaryBtn.addEventListener('click', handleSaveGlossary);

  // History
  el.historySearch.addEventListener('input', () => {
    state.historySearch = el.historySearch.value;
    renderHistory();
  });
  el.refreshHistoryBtn.addEventListener('click', handleRefreshHistory);

  // Runtime Status Strip Refresh
  el.refreshRuntimeBtn.addEventListener('click', () => handleRefreshRuntime(false));

  // Settings (V11: full auto-save on every control with serial queue & debounce; single-engine Paraformer-zh download)
  if (el.engineDownloadBtn) {
    el.engineDownloadBtn.addEventListener('click', handleStartParaformerDownload);
  }
  if (el.engineDownloadCancel) {
    el.engineDownloadCancel.addEventListener('click', handleCancelModelDownload);
  }
  if (el.captureHotkeyBtn) {
    el.captureHotkeyBtn.addEventListener('click', handleCaptureHotkey);
  }
  if (el.hotkeyModeBtn) {
    el.hotkeyModeBtn.addEventListener('click', () => {
      const mode = state.settings.hotkey_mode === 'toggle' ? 'hold' : 'toggle';
      state.settings.hotkey_mode = mode;
      bumpSettingsRevision();
      renderHotkeyControl();
      queueSettingsAutoSave({ hotkey_mode: mode });
    });
  }
  el.settingInputDevice.addEventListener('change', () => {
    const nextInput = el.settingInputDevice.value ? el.settingInputDevice.value : null;
    state.settings.input_device = nextInput;
    bumpSettingsRevision();
    queueSettingsAutoSave({ input_device: nextInput });
  });
  el.refreshDevicesBtn.addEventListener('click', handleRefreshDevices);
  if (el.settingMicWarmStandby) {
    el.settingMicWarmStandby.addEventListener('change', () => {
      const nextWarm = Boolean(el.settingMicWarmStandby.checked);
      state.settings.mic_warm_standby = nextWarm;
      bumpSettingsRevision();
      queueSettingsAutoSave({ mic_warm_standby: nextWarm });
    });
  }
  el.settingLaunchStartup.addEventListener('change', () => {
    if (isStartupControlRestricted()) {
      el.settingLaunchStartup.checked = Boolean(state.settings.launch_on_startup);
      return;
    }
    const nextLaunch = Boolean(el.settingLaunchStartup.checked);
    state.settings.launch_on_startup = nextLaunch;
    bumpSettingsRevision();
    queueSettingsAutoSave({ launch_on_startup: nextLaunch });
  });

  // V5 Streaming Paste Cadence Picker
  if (el.streamingPastePicker) {
    el.streamingPastePicker.addEventListener('click', (e) => {
      const card = e.target.closest('.engine-card');
      if (!card || card.dataset.streaming === undefined) return;
      const nextStreaming = card.dataset.streaming === 'true';
      if (
        nextStreaming === (state.settings.streaming_paste !== false) &&
        nextStreaming === (lastSavedSettings.streaming_paste !== false)
      ) {
        return;
      }
      state.settings.streaming_paste = nextStreaming;
      bumpSettingsRevision();
      renderSettings();
      queueSettingsAutoSave({ streaming_paste: nextStreaming });
    });
  }

  // V5 Optional Cloud Precision Collapsible & Fields
  if (el.cloudCollapsibleToggle) {
    el.cloudCollapsibleToggle.addEventListener('click', () => {
      setCloudPanelOpen(!state.cloudPanelOpen);
    });
  }
  if (el.settingCloudEnabled) {
    el.settingCloudEnabled.addEventListener('change', () => {
      const nextEnabled = Boolean(el.settingCloudEnabled.checked);
      state.settings.cloud_enabled = nextEnabled;
      if (nextEnabled) {
        state.cloudPanelOpen = true;
      }
      bumpSettingsRevision();
      renderCloudControls();
      queueSettingsAutoSave({ cloud_enabled: nextEnabled });
    });
  }
  if (el.settingCloudMode) {
    el.settingCloudMode.addEventListener('change', () => {
      const nextMode = el.settingCloudMode.value || 'llm_polish';
      state.settings.cloud_mode = nextMode;
      bumpSettingsRevision();
      renderCloudControls();
      queueSettingsAutoSave({ cloud_mode: nextMode });
    });
  }
  bindCloudTextAutoSave(el.settingCloudApiBase, 'cloud_api_base');
  bindCloudTextAutoSave(el.settingCloudApiKey, 'cloud_api_key');
  bindCloudTextAutoSave(el.settingCloudModel, 'cloud_model');
  if (el.toggleCloudKeyBtn && el.settingCloudApiKey) {
    el.toggleCloudKeyBtn.addEventListener('click', () => {
      const showing = el.settingCloudApiKey.type === 'text';
      el.settingCloudApiKey.type = showing ? 'password' : 'text';
      el.toggleCloudKeyBtn.textContent = showing ? '显示' : '隐藏';
    });
  }

  // Quick-Add Modal
  el.qaCancel.addEventListener('click', closeQuickAddModal);
  el.qaConfirm.addEventListener('click', handleConfirmQuickAdd);
  el.qaModal.addEventListener('click', (e) => {
    if (e.target === el.qaModal) closeQuickAddModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (state.busy.captureHotkey) {
        return;
      }
      if (state.inlineEditor.open) {
        closeInlineTermEditor();
      } else if (el.qaModal.classList.contains('open')) {
        closeQuickAddModal();
      } else if (state.voice.status === 'recording') {
        handleCancelRecording();
      }
    }
  });

  // Mock-only state preview toggles
  el.mockToggleEmptyBtn.addEventListener('click', async () => {
    state.mockEmptyHistory = !state.mockEmptyHistory;
    mockHelpers.setHistoryEmpty(state.mockEmptyHistory);
    el.mockToggleEmptyBtn.textContent = state.mockEmptyHistory ? '恢复示例记录' : '预览空状态';
    await handleRefreshHistory();
  });

  el.mockToggleModelBtn.addEventListener('click', async () => {
    syncDraftSettingsFromDom();
    state.settings.model_ready = !state.settings.model_ready;
    mockHelpers.setModelReady(state.settings.model_ready);
    el.mockToggleModelBtn.textContent = state.settings.model_ready ? '模拟模型缺失态' : '恢复离线就绪态';
    const modelsData = await getModels().catch(() => null);
    if (modelsData) syncModelsPayload(modelsData);
    await handleRefreshRuntime(true);
    renderSettings();
  });
}

function stopStatePollTimer() {
  if (statePollTimer) {
    clearInterval(statePollTimer);
    statePollTimer = null;
  }
}

function startStatePollFallback() {
  if (statePollTimer || isMockMode()) return;
  statePollTimer = setInterval(async () => {
    try {
      const snap = await getState();
      if (snap) applyVoiceState(snap);
    } catch {
      // Keep waiting silently until backend / SSE recovers
    }
  }, 2000);
}

async function init() {
  let savedTheme = 'auto';
  try {
    savedTheme = localStorage.getItem('voice2text_theme') || localStorage.getItem('voice2orca_theme') || 'auto';
  } catch {
    // ignore
  }
  applyTheme(savedTheme);
  // Default startup mode is always compact (560x230+, zero scrollbars)
  applyWindowModeUI('compact');
  bindEvents();
  setupCompactResizeObserver();

  await probeBackend();
  if (isMockMode()) {
    document.body.classList.add('is-mock');
  }
  await loadAll();

  // Sync initial voice state (& optional backend window_mode) and subscribe to SSE
  try {
    const initialVoice = await getState();
    if (initialVoice) {
      if (initialVoice.window_mode === 'compact' || initialVoice.window_mode === 'expanded') {
        applyWindowModeUI(initialVoice.window_mode);
      }
      applyVoiceState(initialVoice);
    }
  } catch {
    // Keep default idle state if initial state fetch fails
  }

  if (state.windowMode === 'compact') {
    requestCompactAutoResize(true);
  }

  if (unsubscribeSse) {
    unsubscribeSse();
  }
  unsubscribeSse = subscribeEvents(applyVoiceState, (connState) => {
    if (connState === 'connected' || connState === 'mock') {
      stopStatePollTimer();
    } else if (connState === 'reconnecting' || connState === 'disconnected') {
      startStatePollFallback();
    }
  });
  window.addEventListener('beforeunload', () => {
    stopVoiceTickTimer();
    stopStatePollTimer();
    if (compactFlashTimer) {
      clearTimeout(compactFlashTimer);
      compactFlashTimer = null;
    }
    if (compactResizeTimer) {
      clearTimeout(compactResizeTimer);
      compactResizeTimer = null;
    }
    if (justAddedTermTimer) {
      clearTimeout(justAddedTermTimer);
      justAddedTermTimer = null;
    }
    if (autosaveResetTimer) {
      clearTimeout(autosaveResetTimer);
      autosaveResetTimer = null;
    }
    Object.keys(cloudInputDebounceTimers).forEach((key) => {
      if (cloudInputDebounceTimers[key]) {
        clearTimeout(cloudInputDebounceTimers[key]);
        cloudInputDebounceTimers[key] = null;
      }
    });
    if (compactResizeObserver) {
      compactResizeObserver.disconnect();
      compactResizeObserver = null;
    }
    if (unsubscribeSse) {
      unsubscribeSse();
      unsubscribeSse = null;
    }
  });
}

init();
})(window);
