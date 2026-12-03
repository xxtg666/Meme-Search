// 管理后台入口与顶栏状态壳层 (static/js/admin/index.js)
// 对应规格 21.1（登录/会话）、21.2（顶栏状态条、ETA、告警、增量日志抽屉、自适应轮询）

import { request as sharedRequest, ApiError } from '../shared/api.js';
import {
  el,
  clear as clearNode,
  showToast,
  initTheme as sharedInitTheme,
  toggleTheme,
  extractHighlightTerms,
  highlightText,
} from '../shared/dom.js';
import {
  formatDuration,
  formatLocalTime,
  formatTimeOnly,
  formatRelativeTime,
  formatBytes,
} from '../shared/format.js';
import { openLightbox } from '../shared/lightbox.js';

import { createMemesTab } from './memes.js';
import { createSourcesTab } from './sources.js';
import { createToolsTab } from './tools.js';
import { createSettingsTab } from './settings.js';

export { el, clearNode };

// ---------- 复用 shared/api.js（统一 credentials: 'same-origin' + 全局 401 会话过期处理） ----------

export const api = {
  async call(method, path, data, { params, ignore401 = false } = {}) {
    const opts = { method, params };
    if (data !== undefined) {
      if (data instanceof FormData) {
        opts.body = data;
      } else {
        opts.json = data;
      }
    }
    try {
      return await sharedRequest(path, opts);
    } catch (err) {
      if (!ignore401 && err instanceof ApiError && err.status === 401) {
        handleSessionExpired();
      } else if (!ignore401 && err && err.status === 401) {
        handleSessionExpired();
      }
      throw err;
    }
  },
  get(path, opts) {
    return this.call('GET', path, undefined, opts);
  },
  post(path, data, opts) {
    return this.call('POST', path, data, opts);
  },
  put(path, data, opts) {
    return this.call('PUT', path, data, opts);
  },
  patch(path, data, opts) {
    return this.call('PATCH', path, data, opts);
  },
  del(path, data, opts) {
    return this.call('DELETE', path, data, opts);
  },
  upload(path, formData, opts) {
    return this.call('POST', path, formData, opts);
  },
};

export const format = {
  duration(seconds) {
    return formatDuration(seconds) || '<1 分钟';
  },
  localTime(iso, opts) {
    return formatLocalTime(iso, opts) || '—';
  },
  timeOnly(iso) {
    return formatTimeOnly(iso) || formatLocalTime(iso, { seconds: true }) || '';
  },
  relative(iso) {
    return formatRelativeTime(iso) || '—';
  },
  bytes(size) {
    return formatBytes(size) || '0 B';
  },
};

export function errMsg(err) {
  if (!err) return '未知错误';
  if (typeof err === 'string') return err;
  if (err.message) return err.message;
  if (err.detail) {
    return typeof err.detail === 'string' ? err.detail : JSON.stringify(err.detail);
  }
  return '请求失败';
}

// ---------- 轻提示与通用模态框 ----------

export function toast(message, type = 'info', durationMs = 3400) {
  showToast(message, type, durationMs);
}

let activeModalClose = null;

export function closeModal() {
  if (typeof activeModalClose === 'function') {
    const fn = activeModalClose;
    activeModalClose = null;
    fn();
  }
}

export function openModal({ title, size = '', body, footer, onClose, closeOnBackdrop = false }) {
  closeModal();
  const root = document.getElementById('modalRoot');
  const closeBtn = el('button', {
    type: 'button',
    class: 'adm-btn adm-btn-ghost adm-btn-sm',
    'aria-label': '关闭弹窗',
    text: '×',
  });

  const dialogClass = ['modal-dialog', size ? `modal-dialog-${size}` : ''].filter(Boolean).join(' ');
  const bodyEl = el('div', { class: 'modal-body' }, body);
  const footEl = footer ? el('div', { class: 'modal-foot' }, footer) : null;
  const dialog = el('div', { class: dialogClass, role: 'dialog', 'aria-modal': 'true' }, [
    el('div', { class: 'modal-head' }, [
      el('h3', { class: 'modal-title', text: title || '提示' }),
      closeBtn,
    ]),
    bodyEl,
    footEl,
  ]);

  clearNode(root);
  root.appendChild(dialog);
  root.hidden = false;

  const handleKeyDown = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeModal();
    }
  };

  const handleRootClick = (e) => {
    if (closeOnBackdrop && e.target === root) {
      closeModal();
    }
  };

  const doClose = () => {
    document.removeEventListener('keydown', handleKeyDown);
    root.removeEventListener('click', handleRootClick);
    root.hidden = true;
    clearNode(root);
    if (typeof onClose === 'function') {
      onClose();
    }
  };

  activeModalClose = doClose;
  closeBtn.addEventListener('click', () => closeModal());
  document.addEventListener('keydown', handleKeyDown);
  root.addEventListener('click', handleRootClick);

  return { dialog, bodyEl, footEl, close: closeModal };
}

export function confirmDialog({
  title = '请确认操作',
  message = '',
  confirmText = '确认',
  cancelText = '取消',
  danger = false,
  extraNode = null,
}) {
  return new Promise((resolve) => {
    let settled = false;
    const cancelBtn = el('button', {
      type: 'button',
      class: 'adm-btn adm-btn-secondary',
      text: cancelText,
    });
    const okBtn = el('button', {
      type: 'button',
      class: danger ? 'adm-btn adm-btn-danger' : 'adm-btn adm-btn-primary',
      text: confirmText,
    });

    cancelBtn.addEventListener('click', () => {
      settled = true;
      closeModal();
      resolve(false);
    });
    okBtn.addEventListener('click', () => {
      settled = true;
      closeModal();
      resolve(true);
    });

    openModal({
      title,
      size: 'sm',
      body: [
        el('p', { style: 'margin:0 0 8px; line-height:1.6;', text: message }),
        extraNode,
      ],
      footer: [cancelBtn, okBtn],
      onClose: () => {
        if (!settled) resolve(false);
      },
    });
    okBtn.focus();
  });
}

// ---------- 主题切换（复用 shared/dom.js，不保存任何密钥） ----------

function initTheme() {
  try {
    // 清理旧版残留的明文密钥（修复 B-03）
    window.localStorage.removeItem('adminKey');
  } catch {
    // ignore
  }
  sharedInitTheme();
}

// ---------- 全局状态、轮询与日志抽屉 ----------

const state = {
  authenticated: false,
  activeTab: 'memes',
  sinceSeq: 0,
  pollTimer: null,
  pollInFlight: false,
  lastAlertKey: '',
  lastStatus: null,
  logAutoScrollPaused: false,
  tabsInitialized: new Set(),
};

const tabs = {};

function showLoginView(reason = '') {
  state.authenticated = false;
  stopPolling();
  closeModal();
  const adminApp = document.getElementById('adminApp');
  const loginView = document.getElementById('loginView');
  const loginError = document.getElementById('loginError');
  const keyInput = document.getElementById('loginKeyInput');
  adminApp.hidden = true;
  loginView.hidden = false;
  if (reason) {
    loginError.textContent = reason;
    loginError.hidden = false;
  } else {
    loginError.textContent = '';
    loginError.hidden = true;
  }
  if (keyInput) {
    keyInput.value = '';
    keyInput.focus();
  }
}

function handleSessionExpired() {
  if (!state.authenticated) return;
  showLoginView('登录会话已失效，请重新输入管理员密钥');
}

function enterAdminShell() {
  state.authenticated = true;
  document.getElementById('loginView').hidden = true;
  document.getElementById('adminApp').hidden = false;

  const hashTab = (window.location.hash || '').replace(/^#/, '');
  const initialTab = ['memes', 'sources', 'tools', 'settings'].includes(hashTab) ? hashTab : 'memes';
  switchTab(initialTab);
  startPolling(true);
}

export function switchTab(tabName, options = {}) {
  if (!['memes', 'sources', 'tools', 'settings'].includes(tabName)) return;
  state.activeTab = tabName;
  if (window.location.hash !== `#${tabName}`) {
    window.history.replaceState(null, '', `#${tabName}`);
  }

  document.querySelectorAll('.admin-tabs .tab-btn').forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });

  ['memes', 'sources', 'tools', 'settings'].forEach((name) => {
    const panel = document.getElementById(`tab-${name}`);
    if (panel) panel.hidden = name !== tabName;
  });

  const controller = tabs[tabName];
  if (controller) {
    if (!state.tabsInitialized.has(tabName)) {
      state.tabsInitialized.add(tabName);
      controller.mount();
    } else if (typeof controller.onActivate === 'function') {
      controller.onActivate(options);
    }
  }
}

export function setSourcesNoticeDot(visible) {
  const dot = document.getElementById('sourcesNoticeDot');
  if (dot) dot.hidden = !visible;
}

// ---------- 状态轮询与进度条渲染 (21.2 + CONVENTIONS §2 ETA) ----------

function stopPolling() {
  if (state.pollTimer !== null) {
    window.clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

function scheduleNextPoll(statusData) {
  stopPolling();
  if (!state.authenticated || document.hidden) return;
  const fetchRunning = Boolean(statusData?.fetch?.running);
  const maintRunning = Boolean(statusData?.maintenance?.running);
  const ai = statusData?.ai || {};
  const aiRunning = Boolean(
    ai.configured &&
      !ai.paused &&
      ((Array.isArray(ai.current) && ai.current.length > 0) || (ai.queue_pending || 0) > 0)
  );
  const delay = fetchRunning || maintRunning || aiRunning ? 1500 : 5000;
  state.pollTimer = window.setTimeout(() => {
    pollStatus();
  }, delay);
}

export async function pollStatus() {
  if (!state.authenticated || state.pollInFlight || document.hidden) return;
  state.pollInFlight = true;
  try {
    const data = await api.get(`/api/admin/status?since=${encodeURIComponent(state.sinceSeq)}`);
    state.lastStatus = data;
    if (typeof data.latest_seq === 'number' && data.latest_seq > state.sinceSeq) {
      state.sinceSeq = data.latest_seq;
    }
    renderAlerts(data);
    renderFetchTrack(data.fetch, data.last_fetch);
    renderAiTrack(data.ai, data.last_ai);
    renderMaintTrack(data.maintenance);
    if (Array.isArray(data.logs) && data.logs.length > 0) {
      appendLogs(data.logs);
    }
  } catch (err) {
    if (err && err.status === 401) return;
  } finally {
    state.pollInFlight = false;
    if (state.authenticated && !document.hidden) {
      scheduleNextPoll(state.lastStatus);
    }
  }
}

function startPolling(immediate = true) {
  stopPolling();
  if (immediate) {
    pollStatus();
  } else {
    scheduleNextPoll(state.lastStatus);
  }
}

function renderAlerts(data) {
  const fetchCfg = data?.fetch?.configured !== false;
  const aiCfg = data?.ai?.configured !== false;
  const aiPaused = Boolean(data?.ai?.paused);
  const pauseReason = data?.ai?.pause_reason || '';

  const alertKey = JSON.stringify([aiPaused, pauseReason, aiCfg, fetchCfg]);
  if (alertKey === state.lastAlertKey) return;
  state.lastAlertKey = alertKey;

  const stack = document.getElementById('alertStack');
  clearNode(stack);

  if (aiPaused) {
    stack.appendChild(
      el('div', { class: 'alert-banner alert-banner-danger' }, [
        el('span', {
          text: `AI 分析池已暂停：${pauseReason || '鉴权失败或配额受限，请检查 API Key 后恢复'}`,
        }),
        el('div', { style: 'display:flex; gap:6px;' }, [
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-danger adm-btn-sm',
            dataset: { action: 'resume-ai' },
            text: '恢复 AI 分析',
          }),
          el('button', {
            type: 'button',
            class: 'adm-btn adm-btn-secondary adm-btn-sm',
            dataset: { action: 'goto-settings' },
            text: '检查设置',
          }),
        ]),
      ])
    );
  }

  if (!aiCfg) {
    stack.appendChild(
      el('div', { class: 'alert-banner alert-banner-warning' }, [
        el('span', { text: 'AI 未配置（缺少 API Key / Base / Model），新入库梗图将保持待处理状态。' }),
        el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-secondary adm-btn-sm',
          dataset: { action: 'goto-settings' },
          text: '前往系统设置',
        }),
      ])
    );
  }

  if (!fetchCfg) {
    stack.appendChild(
      el('div', { class: 'alert-banner alert-banner-warning' }, [
        el('span', { text: 'Discord 未配置（缺少 DISCORD_BOT_TOKEN），定时频道抓取已跳过。' }),
        el('button', {
          type: 'button',
          class: 'adm-btn adm-btn-secondary adm-btn-sm',
          dataset: { action: 'goto-settings' },
          text: '前往系统设置',
        }),
      ])
    );
  }
}

function renderKpiRow(containerEl, items) {
  if (!containerEl) return;
  clearNode(containerEl);
  if (!items || items.length === 0) {
    containerEl.hidden = true;
    return;
  }
  containerEl.hidden = false;
  items.forEach(({ value, label, tone = '' }) => {
    containerEl.appendChild(
      el('div', { class: 'track-kpi-item' }, [
        el('span', { class: `track-kpi-val${tone ? ` is-${tone}` : ''}`, text: String(value) }),
        el('span', { class: 'track-kpi-label', text: label }),
      ])
    );
  });
}

function renderFetchTrack(fetchState = {}, lastFetch = null) {
  const dot = document.getElementById('fetchDot');
  const badge = document.getElementById('fetchBadge');
  const kpiRow = document.getElementById('fetchKpiRow');
  const barWrap = document.getElementById('fetchProgressWrap');
  const bar = document.getElementById('fetchProgressBar');
  const textEl = document.getElementById('fetchSummaryText');

  if (fetchState.running) {
    dot.className = 'ms-status-dot is-live status-dot';
    badge.className = 'adm-badge adm-badge-accent';
    badge.textContent = '抓取中';
    barWrap.hidden = false;

    const batchTotal = Number(fetchState.batch_total) || 0;
    const batchDone = Number(fetchState.batch_done) || 0;
    const srcTotal = Number(fetchState.source_total) || 0;
    const srcIdx = Number(fetchState.source_index) || 0;
    const pct =
      batchTotal > 0
        ? Math.min(100, Math.round((batchDone / batchTotal) * 100))
        : srcTotal > 0
          ? Math.min(100, Math.round((srcIdx / srcTotal) * 100))
          : 0;
    bar.style.width = `${pct}%`;

    renderKpiRow(kpiRow, [
      { value: `${srcIdx}/${srcTotal}`, label: '来源', tone: 'accent' },
      { value: `${batchDone}/${batchTotal}`, label: '本批' },
      { value: fetchState.created ?? 0, label: '新增', tone: 'emerald' },
      { value: fetchState.skipped ?? 0, label: '跳过' },
    ]);

    const parts = [
      `第 ${srcIdx}/${srcTotal} 个来源${fetchState.source_name ? `（${fetchState.source_name}）` : ''}`,
      `批次 ${batchDone}/${batchTotal}`,
      `扫描 ${fetchState.messages_scanned ?? 0}`,
      `新增 ${fetchState.created ?? 0}`,
      `跳过 ${fetchState.skipped ?? 0}`,
    ];
    if (fetchState.errors) {
      parts.push(`错误 ${fetchState.errors}`);
    }
    textEl.textContent = parts.join(' · ');
    return;
  }

  barWrap.hidden = true;
  bar.style.width = '0%';

  if (fetchState.configured === false) {
    dot.className = 'ms-status-dot is-paused status-dot';
    badge.className = 'adm-badge adm-badge-warning';
    badge.textContent = '未配置';
    renderKpiRow(kpiRow, []);
    textEl.textContent = '未配置 Discord Bot Token';
    return;
  }

  dot.className = 'ms-status-dot status-dot is-ok';
  badge.className = 'adm-badge adm-badge-muted';
  badge.textContent = '空闲';

  if (lastFetch && lastFetch.finished_at) {
    renderKpiRow(kpiRow, [
      { value: lastFetch.created ?? 0, label: '上次新增', tone: 'emerald' },
      { value: lastFetch.messages_scanned ?? 0, label: '扫描消息' },
      { value: lastFetch.skipped ?? 0, label: '跳过' },
    ]);
    const dur = lastFetch.duration_s != null ? `（耗时 ${Number(lastFetch.duration_s).toFixed(1)}s）` : '';
    const parts = [
      `上次完成：${format.localTime(lastFetch.finished_at)}${dur}`,
      `扫描 ${lastFetch.messages_scanned ?? 0}`,
      `新增 ${lastFetch.created ?? 0}`,
      `跳过 ${lastFetch.skipped ?? 0}`,
    ];
    if (lastFetch.errors) {
      parts.push(`错误 ${lastFetch.errors}`);
    }
    textEl.textContent = parts.join(' · ');
  } else {
    renderKpiRow(kpiRow, []);
    textEl.textContent = '空闲 · 暂无抓取记录';
  }
}

function renderAiTrack(ai = {}, lastAi = null) {
  const dot = document.getElementById('aiDot');
  const badge = document.getElementById('aiBadge');
  const etaPill = document.getElementById('aiEtaPill');
  const kpiRow = document.getElementById('aiKpiRow');
  const barWrap = document.getElementById('aiProgressWrap');
  const bar = document.getElementById('aiProgressBar');
  const textEl = document.getElementById('aiSummaryText');
  const curList = document.getElementById('aiCurrentList');

  const currentItems = Array.isArray(ai.current) ? ai.current : [];
  const pending = Number(ai.queue_pending) || 0;
  const roundDone = Number(ai.round_done) || 0;
  const roundTotal = Number(ai.round_total) || 0;
  const isRunning = Boolean(ai.configured !== false && !ai.paused && (currentItems.length > 0 || pending > 0));

  if (ai.paused) {
    dot.className = 'ms-status-dot status-dot is-paused';
    badge.className = 'adm-badge adm-badge-danger';
    badge.textContent = '已暂停';
  } else if (ai.configured === false) {
    dot.className = 'ms-status-dot is-paused status-dot';
    badge.className = 'adm-badge adm-badge-warning';
    badge.textContent = '未配置';
  } else if (isRunning) {
    dot.className = 'ms-status-dot is-live status-dot';
    badge.className = 'adm-badge adm-badge-accent';
    badge.textContent = '分析中';
  } else {
    dot.className = 'ms-status-dot status-dot is-ok';
    badge.className = 'adm-badge adm-badge-muted';
    badge.textContent = '空闲';
  }

  if (isRunning || (ai.paused && (pending > 0 || roundTotal > 0))) {
    barWrap.hidden = false;
    const pct = roundTotal > 0 ? Math.min(100, Math.round((roundDone / roundTotal) * 100)) : 0;
    bar.style.width = `${pct}%`;

    const kpis = [
      { value: `${roundDone}/${roundTotal}`, label: '本轮进度', tone: 'accent' },
      { value: pending, label: '待处理' },
      { value: ai.success ?? 0, label: '成功', tone: 'emerald' },
    ];
    if (ai.rate_per_min !== null && ai.rate_per_min !== undefined) {
      kpis.push({ value: `${Number(ai.rate_per_min).toFixed(1)}/分`, label: '分析速度', tone: 'amber' });
    }
    renderKpiRow(kpiRow, kpis);

    if (etaPill) {
      if (ai.eta_s !== null && ai.eta_s !== undefined) {
        etaPill.textContent = `预计剩余 ${format.duration(ai.eta_s)}`;
        etaPill.hidden = false;
      } else if (isRunning) {
        etaPill.textContent = '预计剩余 估算中…';
        etaPill.hidden = false;
      } else {
        etaPill.hidden = true;
      }
    }

    let line = `待处理 ${pending} · 本轮 ${roundDone}/${roundTotal} · 成功 ${ai.success ?? 0} · 失败 ${ai.failed ?? 0}`;
    // CONVENTIONS §2: AI 速度与预计剩余时间 ETA 显示
    if (ai.rate_per_min !== null && ai.rate_per_min !== undefined) {
      line += ` · 约 ${Number(ai.rate_per_min).toFixed(1)} 张/分钟`;
    }
    if (ai.eta_s !== null && ai.eta_s !== undefined) {
      line += ` · 预计剩余 ${format.duration(ai.eta_s)}`;
    } else if (isRunning) {
      line += ' · 预计剩余 估算中…';
    }
    textEl.textContent = line;
  } else {
    barWrap.hidden = true;
    bar.style.width = '0%';
    if (etaPill) etaPill.hidden = true;
    if (ai.configured === false) {
      renderKpiRow(kpiRow, []);
      textEl.textContent = '未配置 AI 接口参数';
    } else if (lastAi && lastAi.finished_at) {
      renderKpiRow(kpiRow, [
        { value: lastAi.success ?? 0, label: '上次成功', tone: 'emerald' },
        { value: lastAi.failed ?? 0, label: '上次失败' },
      ]);
      textEl.textContent = `上次完成：${format.localTime(lastAi.finished_at)} · 成功 ${lastAi.success ?? 0} · 失败 ${lastAi.failed ?? 0}`;
    } else {
      renderKpiRow(kpiRow, []);
      textEl.textContent = '空闲 · 队列为空';
    }
  }

  clearNode(curList);
  if (currentItems.length > 0) {
    curList.hidden = false;
    currentItems.forEach((item) => {
      const label = `#${item.id} ${item.title || '分析中…'}${item.images > 1 ? ` (${item.images}图)` : ''}`;
      curList.appendChild(el('span', { class: 'current-chip', text: label, title: label }));
    });
  } else {
    curList.hidden = true;
  }
}

function renderMaintTrack(maint = {}) {
  const track = document.getElementById('trackMaint');
  const etaPill = document.getElementById('maintEtaPill');
  const kpiRow = document.getElementById('maintKpiRow');
  if (!maint || !maint.running) {
    track.hidden = true;
    return;
  }
  track.hidden = false;
  document.getElementById('maintName').textContent = maint.name || '维护任务';
  const done = Number(maint.done) || 0;
  const total = Number(maint.total) || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  document.getElementById('maintProgressBar').style.width = `${pct}%`;

  renderKpiRow(kpiRow, [
    { value: `${done}/${total}`, label: '任务进度', tone: 'accent' },
    { value: `${pct}%`, label: '完成率', tone: 'emerald' },
  ]);

  let detail = `已完成 ${done}/${total}`;
  // CONVENTIONS §2: 维护轨道 ETA 显示
  if (maint.eta_s !== null && maint.eta_s !== undefined) {
    const etaStr = format.duration(maint.eta_s);
    detail += ` · 预计剩余 ${etaStr}`;
    if (etaPill) {
      etaPill.textContent = `预计剩余 ${etaStr}`;
      etaPill.hidden = false;
    }
  } else {
    detail += ' · 预计剩余 估算中…';
    if (etaPill) {
      etaPill.textContent = '预计剩余 估算中…';
      etaPill.hidden = false;
    }
  }
  document.getElementById('maintSummaryText').textContent = detail;
}

// ---------- 日志抽屉（只追加新行 ≤500 行 DOM，离开底部或选中文字暂停自动滚动） ----------

const LEVEL_RANK = { DEBUG: 10, INFO: 20, WARNING: 30, WARN: 30, ERROR: 40, CRITICAL: 50 };

function isLogRowMatchingFilter(level, minLevel) {
  if (!minLevel) return true;
  return (LEVEL_RANK[String(level || '').toUpperCase()] || 20) >= (LEVEL_RANK[minLevel] || 20);
}

function hasSelectionInLogList(logList) {
  const sel = window.getSelection ? window.getSelection() : null;
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return false;
  const anchor = sel.anchorNode;
  const focus = sel.focusNode;
  return Boolean((anchor && logList.contains(anchor)) || (focus && logList.contains(focus)));
}

function isLogListNearBottom(logList) {
  return logList.scrollHeight - logList.scrollTop - logList.clientHeight <= 24;
}

function syncLogScrollPauseState() {
  const drawer = document.getElementById('logDrawer');
  const logList = document.getElementById('logList');
  const jumpBtn = document.getElementById('logJumpLatestBtn');
  if (!logList || !jumpBtn || drawer.hidden) return;

  const paused = !isLogListNearBottom(logList) || hasSelectionInLogList(logList);
  state.logAutoScrollPaused = paused;
  jumpBtn.hidden = !paused;
}

function appendLogs(entries) {
  const logList = document.getElementById('logList');
  const badge = document.getElementById('logCountBadge');
  const jumpBtn = document.getElementById('logJumpLatestBtn');
  const filterSelect = document.getElementById('logLevelFilter');
  const drawer = document.getElementById('logDrawer');
  if (!logList) return;

  const minLevel = filterSelect ? filterSelect.value : '';
  const shouldStickBottom =
    drawer.hidden || (!state.logAutoScrollPaused && !hasSelectionInLogList(logList));

  const frag = document.createDocumentFragment();
  for (const item of entries) {
    const lvl = String(item.level || 'INFO').toUpperCase();
    const row = el(
      'div',
      {
        class: 'log-row',
        dataset: { seq: item.seq ?? '', level: lvl },
        hidden: !isLogRowMatchingFilter(lvl, minLevel),
      },
      [
        el('span', {
          class: 'log-row-time',
          title: format.localTime(item.time, { seconds: true }),
          text: format.timeOnly(item.time),
        }),
        el('span', { class: `log-row-level log-level-${lvl}`, text: lvl }),
        el('span', { class: 'log-row-msg', text: item.message || '' }),
      ]
    );
    frag.appendChild(row);
  }
  logList.appendChild(frag);

  // 最多保留 500 行 DOM（修复 B-P4）
  while (logList.childElementCount > 500) {
    logList.removeChild(logList.firstElementChild);
  }

  if (badge) {
    badge.textContent = String(logList.childElementCount);
  }

  if (!drawer.hidden) {
    if (shouldStickBottom) {
      logList.scrollTop = logList.scrollHeight;
      state.logAutoScrollPaused = false;
      jumpBtn.hidden = true;
    } else {
      jumpBtn.hidden = false;
    }
  }
}

function applyLogFilter() {
  const logList = document.getElementById('logList');
  const filterSelect = document.getElementById('logLevelFilter');
  if (!logList || !filterSelect) return;
  const minLevel = filterSelect.value;
  Array.from(logList.children).forEach((row) => {
    row.hidden = !isLogRowMatchingFilter(row.dataset.level, minLevel);
  });
}

function jumpLogsToLatest() {
  const logList = document.getElementById('logList');
  const jumpBtn = document.getElementById('logJumpLatestBtn');
  if (!logList) return;
  if (hasSelectionInLogList(logList)) {
    window.getSelection()?.removeAllRanges();
  }
  logList.scrollTop = logList.scrollHeight;
  state.logAutoScrollPaused = false;
  if (jumpBtn) jumpBtn.hidden = true;
}

function toggleLogDrawer(forceOpen) {
  const drawer = document.getElementById('logDrawer');
  const toggleBtn = document.getElementById('btnToggleLogs');
  const open = typeof forceOpen === 'boolean' ? forceOpen : drawer.hidden;
  drawer.hidden = !open;
  toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open && !state.logAutoScrollPaused) {
    jumpLogsToLatest();
  }
}

// ---------- 顶栏事件与会话操作 ----------

async function handleLoginSubmit(e) {
  e.preventDefault();
  const input = document.getElementById('loginKeyInput');
  const btn = document.getElementById('loginSubmitBtn');
  const errBox = document.getElementById('loginError');
  const key = input.value.trim();
  // 立即清空输入框，绝不写入 localStorage / sessionStorage
  input.value = '';

  if (!key) {
    errBox.textContent = '请输入管理员密钥';
    errBox.hidden = false;
    return;
  }

  btn.disabled = true;
  errBox.hidden = true;
  try {
    await api.post('/api/admin/login', { key }, { ignore401: true });
    enterAdminShell();
    toast('登录成功', 'success');
  } catch (err) {
    errBox.textContent = err?.status === 401 || err?.status === 403 ? '管理员密钥错误' : errMsg(err);
    errBox.hidden = false;
    input.focus();
  } finally {
    btn.disabled = false;
  }
}

async function handleTriggerFetch() {
  const btn = document.getElementById('btnTriggerFetch');
  btn.disabled = true;
  try {
    const res = await api.post('/api/admin/fetch', {});
    if (res && res.status === 'busy') {
      toast('抓取任务正在运行中，请稍候', 'warning');
    } else {
      toast('已触发全量增量抓取', 'success');
      pollStatus();
    }
  } catch (err) {
    toast(`触发抓取失败：${errMsg(err)}`, 'error');
  } finally {
    btn.disabled = false;
  }
}

async function handleResetFailed() {
  const ok = await confirmDialog({
    title: '重置失败项',
    message: '将所有分析状态为“失败 (failed)”的梗图重置为待处理并重新加入 AI 队列，确定执行吗？',
    confirmText: '确认重置',
  });
  if (!ok) return;
  try {
    const res = await api.post('/api/admin/ai/reset-failed', {});
    const count = res?.count ?? res?.reset ?? null;
    toast(count !== null ? `已重置 ${count} 个失败项并入队` : '已重置失败项并加入队列', 'success');
    pollStatus();
    if (state.activeTab === 'memes' && tabs.memes) {
      tabs.memes.reload();
    }
  } catch (err) {
    toast(`重置失败项出错：${errMsg(err)}`, 'error');
  }
}

async function handleResumeAi() {
  try {
    await api.post('/api/admin/ai/resume', {});
    toast('AI 分析池已恢复运行', 'success');
    state.lastAlertKey = '';
    pollStatus();
  } catch (err) {
    toast(`恢复 AI 失败：${errMsg(err)}`, 'error');
  }
}

async function handleLogout() {
  const ok = await confirmDialog({
    title: '退出登录',
    message: '确定退出当前浏览器的后台会话吗？',
    confirmText: '退出',
  });
  if (!ok) return;
  try {
    await api.post('/api/admin/logout', {}, { ignore401: true });
  } catch {
    // ignore
  }
  resetSessionLogs();
  showLoginView();
}

async function handleLogoutAll() {
  const ok = await confirmDialog({
    title: '登出所有设备',
    message: '将重新生成会话签名密钥，当前及所有其他设备上的管理会话都会立即失效，确定继续吗？',
    confirmText: '全部登出',
    danger: true,
  });
  if (!ok) return;
  try {
    await api.post('/api/admin/logout-all', {}, { ignore401: true });
  } catch {
    // ignore
  }
  resetSessionLogs();
  showLoginView('已登出所有设备，请重新登录');
}

function resetSessionLogs() {
  state.sinceSeq = 0;
  state.lastAlertKey = '';
  state.tabsInitialized.clear();
  clearNode(document.getElementById('logList'));
  const badge = document.getElementById('logCountBadge');
  if (badge) badge.textContent = '0';
}

// ---------- 初始化与事件委托 ----------

function bindGlobalEvents() {
  document.getElementById('loginForm').addEventListener('submit', handleLoginSubmit);

  // 顶栏及登录页按钮委托
  document.body.addEventListener('click', (e) => {
    const tabBtn = e.target.closest('.admin-tabs .tab-btn[data-tab]');
    if (tabBtn) {
      e.preventDefault();
      switchTab(tabBtn.dataset.tab);
      return;
    }

    const actionEl = e.target.closest('[data-action]');
    if (!actionEl) return;
    const action = actionEl.dataset.action;

    switch (action) {
      case 'toggle-theme':
        toggleTheme();
        break;
      case 'go-default-tab':
        e.preventDefault();
        switchTab('memes');
        break;
      case 'trigger-fetch':
        handleTriggerFetch();
        break;
      case 'reset-failed':
        handleResetFailed();
        break;
      case 'toggle-logs':
        toggleLogDrawer();
        break;
      case 'close-logs':
        toggleLogDrawer(false);
        break;
      case 'log-jump-latest':
        jumpLogsToLatest();
        break;
      case 'resume-ai':
        handleResumeAi();
        break;
      case 'goto-settings':
        switchTab('settings');
        break;
      case 'logout':
        handleLogout();
        break;
      case 'logout-all':
        handleLogoutAll();
        break;
      default:
        break;
    }
  });

  const logList = document.getElementById('logList');
  logList.addEventListener('scroll', () => {
    syncLogScrollPauseState();
  });
  document.addEventListener('selectionchange', () => {
    const drawer = document.getElementById('logDrawer');
    if (drawer && !drawer.hidden) {
      syncLogScrollPauseState();
    }
  });
  document.getElementById('logLevelFilter').addEventListener('change', applyLogFilter);

  // 页面可见性切换：不可见时暂停轮询，重新可见时立即刷新
  document.addEventListener('visibilitychange', () => {
    if (!state.authenticated) return;
    if (document.hidden) {
      stopPolling();
    } else {
      pollStatus();
    }
  });

  window.addEventListener('hashchange', () => {
    if (!state.authenticated) return;
    const hashTab = (window.location.hash || '').replace(/^#/, '');
    if (['memes', 'sources', 'tools', 'settings'].includes(hashTab) && hashTab !== state.activeTab) {
      switchTab(hashTab);
    }
  });
}

async function bootstrap() {
  initTheme();

  const sharedCtx = {
    api,
    el,
    clearNode,
    format,
    errMsg,
    toast,
    openModal,
    closeModal,
    confirmDialog,
    switchTab,
    pollStatus,
    setSourcesNoticeDot,
    extractHighlightTerms,
    highlightText,
    openLightbox,
  };

  tabs.memes = createMemesTab(document.getElementById('tab-memes'), sharedCtx);
  tabs.sources = createSourcesTab(document.getElementById('tab-sources'), sharedCtx);
  tabs.tools = createToolsTab(document.getElementById('tab-tools'), sharedCtx);
  tabs.settings = createSettingsTab(document.getElementById('tab-settings'), sharedCtx);

  bindGlobalEvents();

  // 21.1 进入后台时调用 GET /api/admin/session 检查并续期会话
  try {
    const res = await api.get('/api/admin/session', { ignore401: true });
    if (res && res.authenticated === false) {
      showLoginView();
    } else {
      enterAdminShell();
    }
  } catch {
    showLoginView();
  }
}

bootstrap();
