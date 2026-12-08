(function (global) {
  'use strict';

  const { getState, isMockMode, probeBackend, subscribeEvents } = global.Voice2OrcaAPI;

  const capsuleEl = document.getElementById('capsule');
  const waveformEl = document.getElementById('waveform');
  const waveBars = Array.from(waveformEl.querySelectorAll('.wave-bar'));
  const recTimerEl = document.getElementById('rec-timer');
  const pastedTextEl = document.getElementById('pasted-text');
  const pastedChipsEl = document.getElementById('pasted-chips');
  const errorMsgEl = document.getElementById('error-msg');
  const errorCodeEl = document.getElementById('error-code');
  const mockDockEl = document.getElementById('mock-dock');
  const mockRunFlowBtn = document.getElementById('mock-run-flow');
  const mockToggleBgBtn = document.getElementById('mock-toggle-bg');

  const VALID_STATUSES = new Set(['idle', 'recording', 'transcribing', 'pasted', 'error']);
  const BAR_WEIGHTS = [0.35, 0.58, 0.82, 1.0, 0.92, 1.0, 0.78, 0.54, 0.34];

  let currentStatus = 'idle';
  let targetLevel = 0;
  let smoothLevel = 0;
  let rafId = null;
  let pastedFadeTimer = null;
  let mockTimers = [];
  let mockRecInterval = null;

  function formatDuration(ms) {
    const sec = Math.max(0, Number(ms) || 0) / 1000;
    return `${sec < 10 ? '0' : ''}${sec.toFixed(1)}s`;
  }

  function clearPastedTimer() {
    if (pastedFadeTimer) {
      clearTimeout(pastedFadeTimer);
      pastedFadeTimer = null;
    }
  }

  function renderWaveLoop(now) {
    if (currentStatus !== 'recording') {
      rafId = null;
      return;
    }
    smoothLevel += (targetLevel - smoothLevel) * 0.25;
    const clamped = Math.max(0.04, Math.min(1, smoothLevel));

    for (let i = 0; i < waveBars.length; i++) {
      const phase = Math.sin(now * 0.011 + i * 0.85) * 0.5 + 0.5;
      const dynamic = 0.45 + phase * 0.55;
      const heightPx = Math.round(4 + clamped * BAR_WEIGHTS[i] * dynamic * 16);
      waveBars[i].style.height = `${Math.max(4, Math.min(20, heightPx))}px`;
    }

    rafId = requestAnimationFrame(renderWaveLoop);
  }

  function startWaveLoop() {
    if (!rafId) {
      rafId = requestAnimationFrame(renderWaveLoop);
    }
  }

  function stopWaveLoop() {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
    smoothLevel = 0;
    waveBars.forEach((bar) => {
      bar.style.height = '4px';
    });
  }

  function renderCorrections(list) {
    pastedChipsEl.replaceChildren();
    if (!Array.isArray(list) || list.length === 0) return;

    const maxVisible = 3;
    const visible = list.slice(0, maxVisible);

    for (const item of visible) {
      const chip = document.createElement('span');
      chip.className = 'correction-chip';

      const fromSpan = document.createElement('span');
      fromSpan.textContent = item.from || '';

      const arrowSpan = document.createElement('span');
      arrowSpan.className = 'chip-arrow';
      arrowSpan.textContent = '→';

      const toSpan = document.createElement('span');
      toSpan.className = 'chip-to';
      toSpan.textContent = item.to || '';

      chip.append(fromSpan, arrowSpan, toSpan);
      pastedChipsEl.appendChild(chip);
    }

    if (list.length > maxVisible) {
      const more = document.createElement('span');
      more.className = 'correction-chip';
      more.textContent = `+${list.length - maxVisible}`;
      pastedChipsEl.appendChild(more);
    }
  }

  function applyState(payload, options = {}) {
    if (!payload || typeof payload !== 'object') return;
    const nextStatus = VALID_STATUSES.has(payload.status) ? payload.status : 'idle';

    clearPastedTimer();
    currentStatus = nextStatus;
    capsuleEl.dataset.status = nextStatus;
    document.body.dataset.currentStatus = nextStatus;

    if (nextStatus === 'recording') {
      targetLevel = Number(payload.level) || 0;
      recTimerEl.textContent = formatDuration(payload.duration_ms);
      startWaveLoop();
    } else {
      stopWaveLoop();
    }

    if (nextStatus === 'pasted') {
      const displayText = (payload.text || '').trim() || '已无损上屏（未发送回车）';
      pastedTextEl.textContent = displayText;
      renderCorrections(payload.corrections_applied || []);

      if (!options.pinPasted) {
        pastedFadeTimer = setTimeout(() => {
          if (currentStatus === 'pasted') {
            applyState({ status: 'idle', timestamp: Date.now() });
            syncMockButtonHighlight('idle');
          }
        }, 1500);
      }
    }

    if (nextStatus === 'error') {
      errorMsgEl.textContent = payload.error_message || '语音输入遇到异常，请稍后重试';
      errorCodeEl.textContent = payload.error_code ? `错误码: ${payload.error_code}` : '';
    }
  }

  /* --------------------------------------------------------------------------
     Mock Preview Controller (only active when backend is offline or ?mock=1)
     -------------------------------------------------------------------------- */
  function clearMockSim() {
    mockTimers.forEach((t) => clearTimeout(t));
    mockTimers = [];
    if (mockRecInterval) {
      clearInterval(mockRecInterval);
      mockRecInterval = null;
    }
  }

  function syncMockButtonHighlight(key) {
    mockDockEl.querySelectorAll('[data-mock-state]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.mockState === key);
    });
  }

  function triggerMockPreset(key) {
    clearMockSim();
    syncMockButtonHighlight(key);

    if (key === 'idle') {
      applyState({ status: 'idle', timestamp: Date.now() });
      return;
    }

    if (key === 'recording') {
      const startedAt = Date.now();
      applyState({ status: 'recording', level: 0.45, duration_ms: 0, timestamp: startedAt });
      mockRecInterval = setInterval(() => {
        const elapsed = Date.now() - startedAt;
        const syntheticLevel = 0.22 + Math.abs(Math.sin(elapsed / 260)) * 0.55 + Math.random() * 0.2;
        applyState({
          status: 'recording',
          level: Math.min(1, syntheticLevel),
          duration_ms: elapsed,
          timestamp: Date.now(),
        });
      }, 80);
      return;
    }

    if (key === 'transcribing') {
      applyState({ status: 'transcribing', level: 0, duration_ms: 1850, timestamp: Date.now() });
      return;
    }

    if (key === 'pasted') {
      applyState(
        {
          status: 'pasted',
          raw_text: '帮我用奥卡叫科德克斯查一下优大步留比',
          text: '帮我用Orca叫Codex查一下UWB',
          corrections_applied: [
            { from: '奥卡', to: 'Orca' },
            { from: '科德克斯', to: 'Codex' },
            { from: '优大步留比', to: 'UWB' },
          ],
          timestamp: Date.now(),
        },
        { pinPasted: true },
      );
      return;
    }

    if (key === 'error_uipi') {
      applyState({
        status: 'error',
        error_code: 'ELEVATED_TARGET_WINDOW',
        error_message: '目标窗口权限更高，请以管理员身份运行 Voice2Text 后重试',
        timestamp: Date.now(),
      });
      return;
    }

    if (key === 'error_model') {
      applyState({
        status: 'error',
        error_code: 'MODEL_NOT_FOUND',
        error_message: '本地离线语音模型缺失，请打开设置面板查看模型路径指引',
        timestamp: Date.now(),
      });
    }
  }

  function runMockEndToEndFlow() {
    clearMockSim();
    syncMockButtonHighlight('recording');

    const startedAt = Date.now();
    applyState({ status: 'recording', level: 0.35, duration_ms: 0, timestamp: startedAt });

    mockRecInterval = setInterval(() => {
      const elapsed = Date.now() - startedAt;
      const level = 0.25 + Math.abs(Math.sin(elapsed / 210)) * 0.5 + Math.random() * 0.22;
      applyState({
        status: 'recording',
        level: Math.min(1, level),
        duration_ms: elapsed,
        timestamp: Date.now(),
      });
    }, 75);

    mockTimers.push(
      setTimeout(() => {
        clearInterval(mockRecInterval);
        mockRecInterval = null;
        syncMockButtonHighlight('transcribing');
        applyState({ status: 'transcribing', duration_ms: 1900, timestamp: Date.now() });
      }, 1900),
    );

    mockTimers.push(
      setTimeout(() => {
        syncMockButtonHighlight('pasted');
        applyState({
          status: 'pasted',
          raw_text: '帮我用奥卡叫科德克斯查一下优大步留比',
          text: '帮我用Orca叫Codex查一下UWB',
          corrections_applied: [
            { from: '奥卡', to: 'Orca' },
            { from: '科德克斯', to: 'Codex' },
            { from: '优大步留比', to: 'UWB' },
          ],
          timestamp: Date.now(),
        });
      }, 3100),
    );
  }

  function setupMockControls() {
    document.body.classList.add('is-mock', 'mock-canvas');

    mockDockEl.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-mock-state]');
      if (btn) {
        triggerMockPreset(btn.dataset.mockState);
      }
    });

    mockRunFlowBtn.addEventListener('click', runMockEndToEndFlow);
    mockToggleBgBtn.addEventListener('click', () => {
      document.body.classList.toggle('mock-bg-dark');
    });

    triggerMockPreset('recording');
  }

  /* --------------------------------------------------------------------------
     Bootstrap
     -------------------------------------------------------------------------- */
  async function init() {
    const connected = await probeBackend();

    if (!connected || isMockMode()) {
      setupMockControls();
      return;
    }

    try {
      const snapshot = await getState();
      applyState(snapshot);
    } catch {
      // Wait for SSE stream
    }

    subscribeEvents((eventPayload) => {
      applyState(eventPayload);
    });
  }

  global.Voice2OrcaOverlay = { applyState };
  global.Voice2TextOverlay = global.Voice2OrcaOverlay;
  init();
})(window);
