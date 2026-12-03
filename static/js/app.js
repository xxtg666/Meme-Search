/**
 * 吊图一堆 — Public Search & Gallery Frontend (`templates/index.html` + `static/js/app.js`).
 * Round 3 Polish:
 * - Natural aspect-ratio shortest-column masonry for BOTH card view (1-4 cols) and compact view (2-5 cols)
 * - Streamlined home card: top header (title + time) -> clean media -> single footer row (<=5 tags + '+N' + '···' menu)
 * - No OCR/description on home cards (full metadata shown inside Lightbox)
 * - Zero source channel names/dropdowns, zero original links, zero /admin links on public pages
 * - Public login-free real-time progress modal via `GET /api/status`
 */

import { apiGet, apiUpload } from './shared/api.js';
import {
  el,
  clear,
  qs,
  qsa,
  delegate,
  extractHighlightTerms,
  highlightText,
  showToast,
  initTheme,
  getResolvedTheme,
  toggleTheme,
  debounce,
  createSvgIcon,
} from './shared/dom.js';
import { formatLocalTime, formatRelativeTime, formatDuration } from './shared/format.js';
import {
  copyAssetImage,
  copyText,
  downloadUrl,
  stitchAndOutput,
  resizeImageForSearch,
} from './shared/clipboard.js';
import { openLightbox } from './shared/lightbox.js';

const PAGE_SIZE = 30;
const MAX_VISIBLE_TAGS = 5;
const FAV_STORAGE_KEY = 'ms_favorites';
const VIEW_STORAGE_KEY = 'ms_view_mode';
const SENSITIVE_PREF_KEY = 'ms_show_sensitive';
const STATUS_POLL_IDLE_MS = 10_000;
const STATUS_POLL_MODAL_MS = 2_000;

function randomSeed() {
  return Math.random().toString(36).slice(2, 10);
}

function loadFavorites() {
  try {
    const raw = localStorage.getItem(FAV_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.map((x) => Number(x)).filter((n) => Number.isInteger(n) && n > 0));
  } catch {
    return new Set();
  }
}

function saveFavorites(favSet) {
  try {
    localStorage.setItem(FAV_STORAGE_KEY, JSON.stringify(Array.from(favSet)));
  } catch {
    // ignore storage errors
  }
}

function loadViewPref() {
  try {
    const v = localStorage.getItem(VIEW_STORAGE_KEY);
    return v === 'compact' ? 'compact' : 'card';
  } catch {
    return 'card';
  }
}

function loadDirectSensitivePref() {
  try {
    return localStorage.getItem(SENSITIVE_PREF_KEY) === '1';
  } catch {
    return false;
  }
}

/** Application State */
const state = {
  q: '',
  sort: 'time', // 'relevance' | 'time' | 'random'
  seed: randomSeed(),
  type: 'all', // 'all' | 'single' | 'multi' | 'animated'
  from: '',
  to: '',
  hideSensitive: false,
  showSensitiveDirect: loadDirectSensitivePref(),
  favOnly: false,
  view: loadViewPref(), // 'card' | 'compact'

  // Special non-paginated modes ('image' | 'similar' | null)
  specialMode: null,
  specialTitle: '',
  specialThumbUrl: '',
  specialThumbIsBlob: false,

  // Data & pagination
  page: 1,
  hasMore: true,
  loading: false,
  requestToken: 0,
  statsInitializing: false,
  totalMemes: 0,

  /** @type {Array<Record<string, any>>} */
  items: [],
  /** @type {Map<number, Record<string, any>>} */
  itemById: new Map(),
  /** @type {Set<number>} */
  favorites: loadFavorites(),
  /** @type {Set<number>} */
  revealedIds: new Set(),

  // Masonry state (shared by both card and compact views)
  colCount: 0,
  /** @type {HTMLElement[]} */
  colEls: [],
  /** @type {number[]} */
  colHeights: [],

  // Tag autocomplete
  /** @type {Array<{ tag: string, count?: number }>} */
  suggestItems: [],
  suggestIndex: -1,
  suggestTokenRange: null,
  popularTagsLoaded: false,
  /** @type {Array<{ tag: string, count: number }>} */
  popularTagsCache: [],

  // Public real-time status polling
  statusModalOpen: false,
  /** @type {Record<string, any> | null} */
  lastStatusData: null,
  /** @type {number | null} */
  statusTimer: null,
  statusFetching: false,
};

// DOM References
const dom = {
  brandReset: qs('#brandReset'),
  totalCountBadge: qs('#totalCountBadge'),
  searchArea: qs('#searchArea'),
  searchForm: qs('#searchForm'),
  searchInput: /** @type {HTMLInputElement} */ (qs('#searchInput')),
  clearSearchBtn: qs('#clearSearchBtn'),
  openImgSearchBtn: qs('#openImgSearchBtn'),
  toggleSyntaxBtn: qs('#toggleSyntaxBtn'),
  closeSyntaxBtn: qs('#closeSyntaxBtn'),
  syntaxPopover: qs('#syntaxPopover'),
  tagSuggestBox: qs('#tagSuggestBox'),

  openStatusBtn: qs('#openStatusBtn'),
  statusDot: qs('#statusDot'),
  statusBtnText: qs('#statusBtnText'),
  themeToggleBtn: qs('#themeToggleBtn'),

  sortGroup: qs('#sortGroup'),
  sortRelevanceBtn: /** @type {HTMLButtonElement} */ (qs('#sortRelevanceBtn')),
  rerollRandomBtn: qs('#rerollRandomBtn'),
  quickTypeGroup: qs('#quickTypeGroup'),

  filterAnchor: qs('#filterAnchor'),
  toggleFilterBtn: qs('#toggleFilterBtn'),
  filterCountBadge: qs('#filterCountBadge'),
  filterPopover: qs('#filterPopover'),
  filterType: /** @type {HTMLSelectElement} */ (qs('#filterType')),
  filterFrom: /** @type {HTMLInputElement} */ (qs('#filterFrom')),
  filterTo: /** @type {HTMLInputElement} */ (qs('#filterTo')),
  filterHideSensitive: /** @type {HTMLInputElement} */ (qs('#filterHideSensitive')),
  prefShowSensitive: /** @type {HTMLInputElement} */ (qs('#prefShowSensitive')),
  resetFilterBtn: qs('#resetFilterBtn'),
  applyFilterBtn: qs('#applyFilterBtn'),

  viewGroup: qs('#viewGroup'),
  toggleTagsDrawerBtn: qs('#toggleTagsDrawerBtn'),
  tagsDrawer: qs('#tagsDrawer'),
  closeTagsDrawerBtn: qs('#closeTagsDrawerBtn'),
  popularTagsList: qs('#popularTagsList'),

  toggleFavModeBtn: qs('#toggleFavModeBtn'),
  favCountBadge: qs('#favCountBadge'),

  modeBanner: qs('#modeBanner'),
  feedContainer: qs('#feedContainer'),
  emptyContainer: qs('#emptyContainer'),
  loadingIndicator: qs('#loadingIndicator'),
  scrollSentinel: qs('#scrollSentinel'),

  statusModal: qs('#statusModal'),
  statusModalDot: qs('#statusModalDot'),
  statusModalChip: qs('#statusModalChip'),
  statusSummaryGrid: qs('#statusSummaryGrid'),
  statusTrackList: qs('#statusTrackList'),
  refreshStatusBtn: qs('#refreshStatusBtn'),
  closeStatusBtn: qs('#closeStatusBtn'),

  imgSearchModal: qs('#imgSearchModal'),
  imgSearchDropzone: qs('#imgSearchDropzone'),
  imgSearchFileInput: /** @type {HTMLInputElement} */ (qs('#imgSearchFileInput')),
  closeImgSearchBtn: qs('#closeImgSearchBtn'),
  backToTopBtn: qs('#backToTopBtn'),
};

/* ---------------- Special Mode Thumbnail Helper ---------------- */

function setSpecialThumb(url, isBlob) {
  if (state.specialThumbUrl && state.specialThumbIsBlob) {
    URL.revokeObjectURL(state.specialThumbUrl);
  }
  state.specialThumbUrl = url || '';
  state.specialThumbIsBlob = Boolean(url && isBlob);
}

/* ---------------- URL State Sync ---------------- */

function readStateFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const q = (params.get('q') || '').trim();
  const rawSort = params.get('sort') || '';
  const type = params.get('type') || 'all';
  const from = params.get('from') || '';
  const to = params.get('to') || '';
  const hideSensitive = params.get('hide_sensitive') === '1' || params.get('hide_sensitive') === 'true';
  const favOnly = params.get('fav') === '1';
  const seed = params.get('seed') || state.seed || randomSeed();

  state.q = q;
  if (rawSort === 'random' || rawSort === 'time' || rawSort === 'relevance') {
    state.sort = rawSort === 'relevance' && !q ? 'time' : rawSort;
  } else {
    state.sort = q ? 'relevance' : 'time';
  }
  state.seed = seed;
  state.type = ['all', 'single', 'multi', 'animated'].includes(type) ? type : 'all';
  state.from = from;
  state.to = to;
  state.hideSensitive = hideSensitive;
  state.favOnly = favOnly;
  state.specialMode = null;
  setSpecialThumb('', false);
}

function writeStateToUrl(replace = false) {
  if (state.specialMode) return;
  const params = new URLSearchParams();
  if (state.q) params.set('q', state.q);
  const defaultSort = state.q ? 'relevance' : 'time';
  if (state.sort !== defaultSort) params.set('sort', state.sort);
  if (state.sort === 'random') params.set('seed', state.seed);
  if (state.type && state.type !== 'all') params.set('type', state.type);
  if (state.from) params.set('from', state.from);
  if (state.to) params.set('to', state.to);
  if (state.hideSensitive) params.set('hide_sensitive', '1');
  if (state.favOnly) params.set('fav', '1');

  const qsStr = params.toString();
  const nextUrl = qsStr ? `${window.location.pathname}?${qsStr}` : window.location.pathname;
  if (nextUrl === `${window.location.pathname}${window.location.search}`) return;

  if (replace) {
    window.history.replaceState(null, '', nextUrl);
  } else {
    window.history.pushState(null, '', nextUrl);
  }
}

/* ---------------- UI Sync ---------------- */

function syncThemeUi() {
  if (!dom.themeToggleBtn) return;
  const isDark = getResolvedTheme() === 'dark';
  clear(dom.themeToggleBtn);
  dom.themeToggleBtn.appendChild(createSvgIcon(isDark ? 'sun' : 'moon', 16));
  dom.themeToggleBtn.title = isDark ? '切换为浅色主题' : '切换为深色主题';
}

function syncFavBadge() {
  const count = state.favorites.size;
  if (dom.favCountBadge) {
    dom.favCountBadge.textContent = String(count);
    dom.favCountBadge.hidden = count === 0;
  }
  if (dom.toggleFavModeBtn) {
    dom.toggleFavModeBtn.classList.toggle('is-active', state.favOnly);
    const labelSpan = qs('#favBtnLabel', dom.toggleFavModeBtn);
    if (labelSpan) {
      clear(labelSpan);
      labelSpan.append(createSvgIcon(state.favOnly ? 'star-filled' : 'star', 14), '收藏夹');
    }
  }
}

function syncControlsFromState() {
  dom.searchInput.value = state.q;
  dom.clearSearchBtn.hidden = !state.q;

  // Sort buttons (relevance only shown when searching)
  dom.sortRelevanceBtn.hidden = !state.q;
  dom.sortRelevanceBtn.disabled = !state.q;
  qsa('[data-sort]', dom.sortGroup).forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-sort') === state.sort);
  });
  dom.rerollRandomBtn.hidden = state.sort !== 'random' || Boolean(state.specialMode);

  // Quick type pills sync
  qsa('[data-quick-type]', dom.quickTypeGroup).forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-quick-type') === state.type);
  });

  // View buttons
  qsa('[data-view]', dom.viewGroup).forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-view') === state.view);
  });

  // Advanced filters popover (no source channel dropdown per Round 3 §3)
  dom.filterType.value = state.type;
  dom.filterFrom.value = state.from;
  dom.filterTo.value = state.to;
  dom.filterHideSensitive.checked = state.hideSensitive;
  dom.prefShowSensitive.checked = state.showSensitiveDirect;

  let activeFilterCount = 0;
  if (state.type === 'single') activeFilterCount += 1;
  if (state.from) activeFilterCount += 1;
  if (state.to) activeFilterCount += 1;
  if (state.hideSensitive) activeFilterCount += 1;

  dom.filterCountBadge.textContent = String(activeFilterCount);
  dom.filterCountBadge.hidden = activeFilterCount === 0;
  dom.toggleFilterBtn.classList.toggle('is-active', activeFilterCount > 0);

  syncFavBadge();
  renderModeBanner();
}

function renderModeBanner() {
  clear(dom.modeBanner);
  if (state.specialMode === 'image' || state.specialMode === 'similar') {
    const infoParts = [];
    if (state.specialThumbUrl) {
      infoParts.push(el('img', { class: 'mode-banner__thumb', src: state.specialThumbUrl, alt: '参考图' }));
    }
    infoParts.push(el('span', { text: state.specialTitle }));
    dom.modeBanner.append(
      el('div', { class: 'mode-banner__info' }, infoParts),
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { bannerAction: 'exit-special' },
        text: '返回常规浏览',
      })
    );
    dom.modeBanner.hidden = false;
    return;
  }

  if (state.favOnly) {
    dom.modeBanner.append(
      el('div', { class: 'mode-banner__info' }, [
        createSvgIcon('star-filled', 16),
        el('span', { text: `当前正在浏览本地收藏夹（共收藏 ${state.favorites.size} 张）` }),
      ]),
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { bannerAction: 'exit-fav' },
        text: '显示全部吊图',
      })
    );
    dom.modeBanner.hidden = false;
    return;
  }

  dom.modeBanner.hidden = true;
}

/* ---------------- Public Real-Time Progress Modal ---------------- */

function getStatusActivity(data) {
  if (!data || typeof data !== 'object') {
    return { active: false, paused: false, label: '进度' };
  }
  const fetchObj = data.fetch || {};
  const aiObj = data.ai || {};
  const maintObj = data.maintenance || {};

  if (fetchObj.running) {
    const label =
      fetchObj.source_total > 0
        ? `抓取中 ${fetchObj.source_index || 0}/${fetchObj.source_total}`
        : '抓取中';
    return { active: true, paused: false, label };
  }

  const aiActive =
    Boolean(aiObj.configured) &&
    !aiObj.paused &&
    ((Number(aiObj.active_count) || 0) > 0 || (Number(aiObj.queue_pending) || 0) > 0);
  if (aiActive) {
    const eta = aiObj.eta_s != null ? formatDuration(aiObj.eta_s) : '';
    const label = eta ? `分析中 · 剩 ${eta}` : '分析中';
    return { active: true, paused: false, label };
  }

  if (maintObj.running) {
    const eta = maintObj.eta_s != null ? formatDuration(maintObj.eta_s) : '';
    const label = eta ? `维护中 · 剩 ${eta}` : '维护中';
    return { active: true, paused: false, label };
  }

  if (aiObj.paused) {
    return { active: false, paused: true, label: 'AI 已暂停' };
  }

  return { active: false, paused: false, label: '进度' };
}

function renderStatusTopbar(data) {
  const act = getStatusActivity(data);
  dom.statusBtnText.textContent = act.label;
  dom.openStatusBtn.classList.toggle('is-live', act.active);
  dom.openStatusBtn.classList.toggle('is-paused', !act.active && act.paused);
  dom.statusDot.classList.toggle('is-live', act.active);
  dom.statusDot.classList.toggle('is-paused', !act.active && act.paused);

  const summary = data && data.summary;
  if (summary && typeof summary.success === 'number') {
    state.totalMemes = summary.success;
    state.statsInitializing = summary.success === 0;
    dom.totalCountBadge.textContent = String(summary.success);
    dom.totalCountBadge.hidden = false;
  }
}

function buildProgressBar(done, total) {
  const pct = total > 0 ? Math.min(100, Math.max(0, Math.round((done / total) * 100))) : 0;
  return el('div', { class: 'ms-progress-track' }, [
    el('div', { class: 'ms-progress-fill', style: { width: `${pct}%` } }),
  ]);
}

function renderStatusModalContent(data) {
  if (!data || typeof data !== 'object') {
    clear(dom.statusSummaryGrid);
    clear(dom.statusTrackList);
    dom.statusTrackList.appendChild(
      el('div', { class: 'status-track' }, [
        el('div', { class: 'status-track__meta', text: '正在获取实时状态…' }),
      ])
    );
    return;
  }

  const act = getStatusActivity(data);
  dom.statusModalDot.classList.toggle('is-live', act.active);
  dom.statusModalDot.classList.toggle('is-paused', !act.active && act.paused);
  dom.statusModalChip.classList.toggle('is-live', act.active);
  dom.statusModalChip.classList.toggle('is-paused', !act.active && act.paused);
  dom.statusModalChip.textContent = act.active ? '运行中' : act.paused ? '已暂停' : '空闲';

  // Summary cards: 已收录 / 待分析 / 失败
  const summary = data.summary || { success: 0, pending: 0, failed: 0 };
  clear(dom.statusSummaryGrid);
  dom.statusSummaryGrid.append(
    el('div', { class: 'status-stat-card' }, [
      el('span', { class: 'status-stat-card__label', text: '已收录' }),
      el('span', {
        class: 'status-stat-card__value status-stat-card__value--success',
        text: String(summary.success ?? 0),
      }),
    ]),
    el('div', { class: 'status-stat-card' }, [
      el('span', { class: 'status-stat-card__label', text: '待分析' }),
      el('span', {
        class: 'status-stat-card__value status-stat-card__value--pending',
        text: String(summary.pending ?? 0),
      }),
    ]),
    el('div', { class: 'status-stat-card' }, [
      el('span', { class: 'status-stat-card__label', text: '失败' }),
      el('span', {
        class:
          (summary.failed || 0) > 0
            ? 'status-stat-card__value status-stat-card__value--failed'
            : 'status-stat-card__value',
        text: String(summary.failed ?? 0),
      }),
    ])
  );

  // Track cards
  clear(dom.statusTrackList);

  // 1. Fetch Track (no source_name displayed per Round 3 §3)
  const fetchObj = data.fetch || {};
  const lastFetch = data.last_fetch || null;
  const fetchChildren = [
    el('div', { class: 'status-track__head' }, [
      el('span', { text: '图源同步' }),
      el('span', {
        class: fetchObj.running ? 'status-state-chip is-live' : 'status-state-chip',
        text: fetchObj.running ? '抓取中' : fetchObj.configured === false ? '未配置' : '空闲',
      }),
    ]),
  ];

  if (fetchObj.running) {
    if (fetchObj.batch_total > 0) {
      fetchChildren.push(buildProgressBar(fetchObj.batch_done || 0, fetchObj.batch_total));
    }
    const parts = [];
    if (fetchObj.source_total > 0) {
      parts.push(`进度 ${fetchObj.source_index || 0}/${fetchObj.source_total}`);
    }
    if (fetchObj.batch_total > 0) {
      parts.push(`批次 ${fetchObj.batch_done || 0}/${fetchObj.batch_total}`);
    }
    parts.push(`已扫描 ${fetchObj.messages_scanned || 0} 条`);
    parts.push(`新增 ${fetchObj.created || 0} · 跳过 ${fetchObj.skipped || 0}`);
    fetchChildren.push(el('div', { class: 'status-track__meta', text: parts.join(' · ') }));
  } else if (fetchObj.configured === false) {
    fetchChildren.push(
      el('div', { class: 'status-track__meta', text: '自动同步尚未配置。' })
    );
  } else if (lastFetch && lastFetch.finished_at) {
    const dur = lastFetch.duration_s != null ? `${Number(lastFetch.duration_s).toFixed(1)} 秒` : '';
    fetchChildren.push(
      el('div', {
        class: 'status-track__meta',
        text: `上次完成：${formatRelativeTime(lastFetch.finished_at)}（${formatLocalTime(lastFetch.finished_at)}）${dur ? ` · 耗时 ${dur}` : ''} · 扫描 ${lastFetch.messages_scanned || 0} · 新增 ${lastFetch.created || 0} · 跳过 ${lastFetch.skipped || 0}`,
      })
    );
  } else {
    fetchChildren.push(el('div', { class: 'status-track__meta', text: '当前空闲，暂无同步记录。' }));
  }
  dom.statusTrackList.appendChild(el('div', { class: 'status-track' }, fetchChildren));

  // 2. AI Analysis Queue Track
  const aiObj = data.ai || {};
  const lastAi = data.last_ai || null;
  const aiRunning =
    Boolean(aiObj.configured) &&
    !aiObj.paused &&
    ((Number(aiObj.active_count) || 0) > 0 || (Number(aiObj.queue_pending) || 0) > 0);

  const aiBadgeText = aiObj.paused
    ? '已暂停'
    : aiObj.configured === false
      ? '未配置'
      : aiRunning
        ? '分析中'
        : '空闲';
  const aiBadgeClass = aiRunning
    ? 'status-state-chip is-live'
    : aiObj.paused
      ? 'status-state-chip is-paused'
      : 'status-state-chip';

  const aiChildren = [
    el('div', { class: 'status-track__head' }, [
      el('span', { text: 'AI 分析队列' }),
      el('span', { class: aiBadgeClass, text: aiBadgeText }),
    ]),
  ];

  if (aiObj.configured === false) {
    aiChildren.push(
      el('div', { class: 'status-track__meta', text: 'AI 分析服务尚未配置，新入库图片暂保持待分析状态。' })
    );
  } else if (aiObj.paused) {
    aiChildren.push(
      el('div', {
        class: 'status-track__meta',
        text: `AI 分析已暂停（待处理 ${aiObj.queue_pending || 0} 张），请稍后再试。`,
      })
    );
  } else if (aiRunning) {
    const rTotal = Number(aiObj.round_total) || 0;
    const rDone = Number(aiObj.round_done) || 0;
    aiChildren.push(buildProgressBar(rDone, rTotal));

    const metaNodes = [
      el('span', { text: `本轮 ${rDone}/${rTotal}` }),
      el('span', { text: `待处理 ${aiObj.queue_pending || 0}` }),
      el('span', { text: `进行中 ${aiObj.active_count || 0}` }),
      el('span', { text: `成功 ${aiObj.success || 0} · 失败 ${aiObj.failed || 0}` }),
    ];
    if (aiObj.rate_per_min != null) {
      metaNodes.push(el('span', { class: 'status-eta-pill', text: `约 ${Number(aiObj.rate_per_min).toFixed(1)} 张/分钟` }));
    }
    const etaText = aiObj.eta_s != null ? `预计剩余 ${formatDuration(aiObj.eta_s)}` : '预计剩余 估算中…';
    metaNodes.push(el('span', { class: 'status-eta-pill', text: etaText }));
    aiChildren.push(el('div', { class: 'status-track__meta' }, metaNodes));
  } else if (lastAi && lastAi.finished_at) {
    aiChildren.push(
      el('div', {
        class: 'status-track__meta',
        text: `上次完成：${formatRelativeTime(lastAi.finished_at)}（${formatLocalTime(lastAi.finished_at)}） · 成功 ${lastAi.success || 0} · 失败 ${lastAi.failed || 0}`,
      })
    );
  } else {
    aiChildren.push(el('div', { class: 'status-track__meta', text: '队列空闲，所有图片已处理完毕。' }));
  }
  dom.statusTrackList.appendChild(el('div', { class: 'status-track' }, aiChildren));

  // 3. Maintenance Track (shown when running)
  const maintObj = data.maintenance || {};
  if (maintObj.running) {
    const mDone = Number(maintObj.done) || 0;
    const mTotal = Number(maintObj.total) || 0;
    const mEtaText = maintObj.eta_s != null ? `预计剩余 ${formatDuration(maintObj.eta_s)}` : '预计剩余 估算中…';
    dom.statusTrackList.appendChild(
      el('div', { class: 'status-track' }, [
        el('div', { class: 'status-track__head' }, [
          el('span', { text: `维护任务：${maintObj.name || '执行中'}` }),
          el('span', { class: 'status-state-chip is-live', text: '运行中' }),
        ]),
        buildProgressBar(mDone, mTotal),
        el('div', { class: 'status-track__meta' }, [
          el('span', { text: `进度 ${mDone}/${mTotal}` }),
          el('span', { class: 'status-eta-pill', text: mEtaText }),
        ]),
      ])
    );
  }
}

async function fetchPublicStatus() {
  if (state.statusFetching) return;
  state.statusFetching = true;
  try {
    const data = await apiGet('/api/status');
    state.lastStatusData = data;
    renderStatusTopbar(data);
    if (state.statusModalOpen) {
      renderStatusModalContent(data);
    }
  } catch {
    // non-fatal; keep existing status UI
  } finally {
    state.statusFetching = false;
  }
}

function scheduleStatusPoll() {
  if (state.statusTimer !== null) {
    window.clearTimeout(state.statusTimer);
    state.statusTimer = null;
  }
  if (document.hidden) return;
  const interval = state.statusModalOpen ? STATUS_POLL_MODAL_MS : STATUS_POLL_IDLE_MS;
  state.statusTimer = window.setTimeout(async () => {
    await fetchPublicStatus();
    scheduleStatusPoll();
  }, interval);
}

function openStatusModal() {
  state.statusModalOpen = true;
  dom.statusModal.hidden = false;
  renderStatusModalContent(state.lastStatusData);
  fetchPublicStatus().then(scheduleStatusPoll);
}

function closeStatusModal() {
  if (!state.statusModalOpen) return;
  state.statusModalOpen = false;
  dom.statusModal.hidden = true;
  scheduleStatusPoll();
}

/* ---------------- Natural Aspect-Ratio Masonry (Both Card & Compact Views) ---------------- */

function computeMasonryCols() {
  const vw = window.innerWidth;
  if (state.view === 'compact') {
    if (vw >= 1400) return 5;
    if (vw >= 1080) return 4;
    if (vw >= 680) return 3;
    return 2;
  }
  if (vw >= 1440) return 4;
  if (vw >= 960) return 3;
  if (vw >= 580) return 2;
  return 1;
}

function setupFeedStructure() {
  clear(dom.feedContainer);
  const cols = computeMasonryCols();
  state.colCount = cols;
  state.colEls = [];
  state.colHeights = new Array(cols).fill(0);

  const masonryClass = state.view === 'compact' ? 'masonry masonry--compact' : 'masonry';
  const masonry = el('div', { class: masonryClass });
  masonry.style.setProperty('--cols', String(cols));
  for (let i = 0; i < cols; i += 1) {
    const col = el('div', { class: 'masonry__col' });
    state.colEls.push(col);
    masonry.appendChild(col);
  }
  dom.feedContainer.appendChild(masonry);
}

function isMemeRevealed(meme) {
  if (!meme.is_spoiler && !meme.is_nsfw) return true;
  if (state.showSensitiveDirect) return true;
  return state.revealedIds.has(meme.id);
}

function estimateCardWeight(meme) {
  const cover = meme.assets && meme.assets[0];
  const w = Math.max(1, (cover && cover.width) || 480);
  const h = Math.max(1, (cover && cover.height) || 480);
  const ratio = Math.min(Math.max(h / w, 0.28), 2.4);
  if (state.view === 'compact') {
    return ratio;
  }
  // Streamlined card: header + single footer row (no OCR/desc on home card)
  return ratio + 0.34;
}

function buildSimilarBadge(meme) {
  if (state.specialMode !== 'similar' && state.specialMode !== 'image') return null;

  const matchType = meme.match_type || 'visual';
  if (matchType === 'tag') {
    const shared = Array.isArray(meme.shared_tags) ? meme.shared_tags : [];
    const label = shared.length > 0 ? `同款梗 · ${shared.length}标签` : '标签相似';
    const tip = shared.length > 0 ? `共同标签：${shared.map((t) => `#${t}`).join('、')}` : '基于标签主题相似';
    return el('span', {
      class: 'meme-badge meme-badge--tag-sim',
      title: tip,
      style: { pointerEvents: 'auto' },
      text: label,
    });
  }

  const dist = meme.distance;
  if (dist === undefined || dist === null) {
    return el('span', { class: 'meme-badge meme-badge--visual', text: '画面相似' });
  }
  const isHigh = Number(dist) <= 6;
  return el('span', {
    class: isHigh ? 'meme-badge meme-badge--visual-high' : 'meme-badge meme-badge--visual',
    title: `感知哈希距离：${dist}`,
    style: { pointerEvents: 'auto' },
    text: isHigh ? '高度相似' : '画面相似',
  });
}

function closeAllMoreMenus(exceptMenu = null) {
  qsa('.card-more-menu:not([hidden])', dom.feedContainer).forEach((menu) => {
    if (menu !== exceptMenu) {
      /** @type {HTMLElement} */ (menu).hidden = true;
    }
  });
}

function buildMemeCard(meme, terms) {
  const assets = Array.isArray(meme.assets) ? meme.assets : [];
  const cover = assets[0] || { url: '', thumb_url: '', width: 480, height: 480 };
  const w = Math.max(1, cover.width || 480);
  const h = Math.max(1, cover.height || 480);
  const clampedH = Math.min(h, Math.round(2.4 * w));

  const staticSrc = cover.thumb_url || cover.url;
  const animSrc = cover.preview_url || cover.url;
  const revealed = isMemeRevealed(meme);
  const isFav = state.favorites.has(meme.id);
  const imgCount = meme.image_count || assets.length;

  // Lightweight top-left badges ONLY (pure linear SVG icons, zero Emoji, zero action buttons on image!)
  const badges = [];
  if (imgCount > 1) {
    badges.push(el('span', { class: 'meme-badge' }, [createSvgIcon('layers', 13), String(imgCount)]));
  }
  if (meme.is_animated) {
    badges.push(
      el('span', {
        class: 'meme-badge meme-badge--gif',
        dataset: { cardAction: 'toggle-gif', id: String(meme.id) },
        style: { pointerEvents: 'auto', cursor: 'pointer' },
        title: '悬停或点击预览动图',
        text: 'GIF',
      })
    );
  }
  if (meme.is_long) {
    badges.push(el('span', { class: 'meme-badge' }, [createSvgIcon('scroll-tall', 13), '长图']));
  }
  const simBadge = buildSimilarBadge(meme);
  if (simBadge) {
    badges.push(simBadge);
  }

  const imgEl = el('img', {
    class: revealed ? 'meme-media__img' : 'meme-media__img is-blurred',
    src: staticSrc,
    alt: meme.title || `吊图 #${meme.id}`,
    loading: 'lazy',
    decoding: 'async',
    dataset: {
      staticSrc,
      animSrc: meme.is_animated ? animSrc : '',
    },
  });

  const mediaChildren = [imgEl];
  if (badges.length > 0) {
    mediaChildren.push(el('div', { class: 'meme-badges' }, badges));
  }

  if (meme.is_spoiler || meme.is_nsfw) {
    const label = meme.is_nsfw && meme.is_spoiler ? 'NSFW · 剧透' : meme.is_nsfw ? 'NSFW' : '剧透';
    mediaChildren.push(
      el(
        'button',
        {
          type: 'button',
          class: 'sensitive-overlay',
          dataset: { cardAction: 'reveal', id: String(meme.id) },
          hidden: revealed,
        },
        [
          el('span', { class: 'sensitive-overlay__pill', text: label }),
          el('span', { class: 'sensitive-overlay__hint', text: '点击显示' }),
        ]
      )
    );
  }

  if (state.view === 'compact') {
    mediaChildren.push(
      el('div', { class: 'compact-caption' }, [
        el('span', { class: 'compact-caption__title', text: meme.title || `#${meme.id}` }),
      ])
    );
  }

  // Natural aspect ratio applied to BOTH card view and compact view (Round 3 §1)
  const mediaWrap = el(
    'div',
    {
      class: 'meme-media',
      style: { aspectRatio: `${w} / ${clampedH}` },
      dataset: { cardAction: 'open', id: String(meme.id) },
    },
    mediaChildren
  );

  // Compact View: natural aspect-ratio pure image + subtle hover title, ZERO buttons on image
  if (state.view === 'compact') {
    return el(
      'article',
      { class: 'meme-card meme-card--compact', dataset: { memeId: String(meme.id) } },
      [mediaWrap]
    );
  }

  // Streamlined Card View (Round 3 §2):
  // 1) Top Header (Title + Relative Time) ABOVE Image
  const cardHead = el('div', { class: 'meme-head' }, [
    el('h3', { class: 'meme-title' }, [highlightText(meme.title || `#${meme.id}`, terms)]),
    el('time', {
      class: 'meme-time',
      datetime: meme.posted_at || '',
      title: formatLocalTime(meme.posted_at, { seconds: true }),
      text: formatRelativeTime(meme.posted_at),
    }),
  ]);

  // 3) Single Compact Bottom Row: Tags (<=5 + '+N') on Left + '···' Menu on Bottom-Right
  const allTags = Array.isArray(meme.tags) ? meme.tags : [];
  const visibleTags = allTags.slice(0, MAX_VISIBLE_TAGS);
  const overflowCount = allTags.length - visibleTags.length;
  const tagNodes = visibleTags.map((tag) =>
    el(
      'button',
      {
        type: 'button',
        class: 'meme-tag',
        dataset: { cardAction: 'tag', tag },
      },
      ['#', highlightText(tag, terms)]
    )
  );
  if (overflowCount > 0) {
    tagNodes.push(
      el('button', {
        type: 'button',
        class: 'meme-tag meme-tag--more',
        dataset: { cardAction: 'open', id: String(meme.id) },
        title: '点击打开灯箱查看全部标签',
        text: `+${overflowCount}`,
      })
    );
  }

  const moreItems = [
    el('button', {
      type: 'button',
      class: 'card-more-item',
      dataset: { cardAction: 'copy-img', id: String(meme.id) },
      text: '复制图片',
    }),
    el('button', {
      type: 'button',
      class: 'card-more-item',
      dataset: { cardAction: 'similar', id: String(meme.id) },
      text: '找相似',
    }),
    el(
      'button',
      {
        type: 'button',
        class: isFav ? 'card-more-item is-fav' : 'card-more-item',
        dataset: { cardAction: 'fav', id: String(meme.id) },
      },
      [createSvgIcon(isFav ? 'star-filled' : 'star', 14), isFav ? '取消收藏' : '加入收藏']
    ),
    el('button', {
      type: 'button',
      class: 'card-more-item',
      dataset: { cardAction: 'download', id: String(meme.id) },
      text: '下载原图',
    }),
  ];
  if (meme.text_content) {
    moreItems.push(
      el('button', {
        type: 'button',
        class: 'card-more-item',
        dataset: { cardAction: 'copy-text', id: String(meme.id) },
        text: '复制图中文字',
      })
    );
  }
  moreItems.push(
    el('button', {
      type: 'button',
      class: 'card-more-item',
      dataset: { cardAction: 'share', id: String(meme.id) },
      text: '复制分享链接',
    })
  );
  if (imgCount > 1) {
    moreItems.push(
      el('button', {
        type: 'button',
        class: 'card-more-item',
        dataset: { cardAction: 'stitch-copy', id: String(meme.id) },
        text: '拼成长图并复制',
      }),
      el('button', {
        type: 'button',
        class: 'card-more-item',
        dataset: { cardAction: 'stitch-download', id: String(meme.id) },
        text: '拼成长图并下载',
      })
    );
  }

  const moreWrap = el('div', { class: 'card-more-wrap' }, [
    el('button', {
      type: 'button',
      class: 'card-more-btn',
      dataset: { cardAction: 'toggle-more', id: String(meme.id) },
      title: '更多操作',
      'aria-label': '更多操作',
      text: '···',
    }),
    el('div', { class: 'card-more-menu', hidden: true }, moreItems),
  ]);

  const cardFoot = el('div', { class: 'meme-foot' }, [
    tagNodes.length > 0 ? el('div', { class: 'meme-tags' }, tagNodes) : null,
    moreWrap,
  ]);

  return el(
    'article',
    { class: 'meme-card', dataset: { memeId: String(meme.id) } },
    [cardHead, mediaWrap, cardFoot]
  );
}

function appendCardsToFeed(memes) {
  const terms = extractHighlightTerms(state.q);
  if (state.colEls.length === 0) {
    setupFeedStructure();
  }

  for (const meme of memes) {
    let shortestIdx = 0;
    for (let i = 1; i < state.colHeights.length; i += 1) {
      if (state.colHeights[i] < state.colHeights[shortestIdx]) {
        shortestIdx = i;
      }
    }
    const card = buildMemeCard(meme, terms);
    state.colEls[shortestIdx].appendChild(card);
    state.colHeights[shortestIdx] += estimateCardWeight(meme);
  }
}

function rerenderAllItems() {
  setupFeedStructure();
  if (state.items.length > 0) {
    appendCardsToFeed(state.items);
  }
  renderModeBanner();
  renderEmptyState();
}

function renderEmptyState() {
  clear(dom.emptyContainer);
  if (state.loading || state.items.length > 0) {
    dom.emptyContainer.hidden = true;
    return;
  }

  dom.emptyContainer.hidden = false;

  if (state.favOnly && state.favorites.size === 0) {
    dom.emptyContainer.appendChild(
      el('div', { class: 'empty-box' }, [
        el('h2', { class: 'empty-box__title', text: '收藏夹还是空的' }),
        el('p', {
          class: 'empty-box__desc',
          text: '浏览吊图时点击卡片右下角 ··· 菜单中的「加入收藏」即可收藏到本地浏览器。',
        }),
        el('button', {
          type: 'button',
          class: 'ms-btn ms-btn--primary',
          dataset: { emptyAction: 'exit-fav' },
          text: '返回浏览全部吊图',
        }),
      ])
    );
    return;
  }

  const hasQueryOrFilter =
    Boolean(state.q) ||
    state.type !== 'all' ||
    Boolean(state.from) ||
    Boolean(state.to) ||
    state.hideSensitive ||
    Boolean(state.specialMode);

  if (!hasQueryOrFilter && state.statsInitializing) {
    dom.emptyContainer.appendChild(
      el('div', { class: 'empty-box' }, [
        el('h2', { class: 'empty-box__title', text: '图库正在初始化' }),
        el('p', {
          class: 'empty-box__desc',
          text: '系统正在抓取或使用 AI 分析吊图，你可以点击右上角「进度」实时查看处理速度与预计剩余时间。',
        }),
        el('div', { style: { display: 'flex', justifyContent: 'center', gap: '10px' } }, [
          el('button', {
            type: 'button',
            class: 'ms-btn ms-btn--primary',
            dataset: { emptyAction: 'open-status' },
            text: '查看实时进度',
          }),
          el('button', {
            type: 'button',
            class: 'ms-btn',
            dataset: { emptyAction: 'reload' },
            text: '刷新看看',
          }),
        ]),
      ])
    );
    return;
  }

  dom.emptyContainer.appendChild(
    el('div', { class: 'empty-box' }, [
      el('h2', { class: 'empty-box__title', text: '没有找到匹配的吊图' }),
      el('p', {
        class: 'empty-box__desc',
        text: '试试缩短关键词、用「词A | 词B」放宽条件、使用 #标签 搜索，或清除当前筛选条件。',
      }),
      hasQueryOrFilter
        ? el('button', {
            type: 'button',
            class: 'ms-btn ms-btn--primary',
            dataset: { emptyAction: 'reset-all' },
            text: '清空搜索与筛选',
          })
        : null,
    ])
  );
}

/* ---------------- Data Loading & Infinite Scroll ---------------- */

function checkSentinelFill() {
  if (state.loading || !state.hasMore || state.specialMode) return;
  const rect = dom.scrollSentinel.getBoundingClientRect();
  if (rect.top <= window.innerHeight + 440) {
    loadMemes(false);
  }
}

async function loadMemes(reset = false) {
  if (state.specialMode) return;
  if (state.loading && !reset) return;
  if (!state.hasMore && !reset) return;

  const token = ++state.requestToken;
  if (reset) {
    state.page = 1;
    state.hasMore = true;
    state.items = [];
    state.itemById.clear();
    setupFeedStructure();
    dom.emptyContainer.hidden = true;
  }

  if (state.favOnly && state.favorites.size === 0) {
    state.hasMore = false;
    state.loading = false;
    dom.loadingIndicator.hidden = true;
    renderEmptyState();
    return;
  }

  state.loading = true;
  dom.loadingIndicator.hidden = false;

  try {
    const params = {
      q: state.q || undefined,
      sort: state.sort,
      seed: state.sort === 'random' ? state.seed : undefined,
      type: state.type !== 'all' ? state.type : undefined,
      from: state.from || undefined,
      to: state.to || undefined,
      hide_sensitive: state.hideSensitive ? true : undefined,
      ids: state.favOnly ? Array.from(state.favorites).join(',') : undefined,
      page: state.page,
      page_size: PAGE_SIZE,
    };

    const data = await apiGet('/api/memes', params);
    if (token !== state.requestToken) return;

    const fetched = Array.isArray(data?.items) ? data.items : [];
    for (const item of fetched) {
      state.items.push(item);
      state.itemById.set(item.id, item);
    }

    appendCardsToFeed(fetched);
    state.hasMore = Boolean(data?.has_more) && fetched.length > 0;
    if (fetched.length > 0) {
      state.page += 1;
    }
  } catch (err) {
    if (token !== state.requestToken) return;
    showToast(err instanceof Error ? err.message : '加载吊图失败', 'error');
    state.hasMore = false;
  } finally {
    if (token === state.requestToken) {
      state.loading = false;
      dom.loadingIndicator.hidden = true;
      renderEmptyState();
      window.requestAnimationFrame(checkSentinelFill);
    }
  }
}

async function loadInitialMeta() {
  try {
    const stats = await apiGet('/api/stats');
    if (stats && typeof stats === 'object') {
      state.totalMemes = Number(stats.total) || 0;
      state.statsInitializing = Boolean(stats.initializing);
      dom.totalCountBadge.textContent = String(state.totalMemes);
      dom.totalCountBadge.hidden = false;
      if (state.items.length === 0 && !state.loading) {
        renderEmptyState();
      }
    }
  } catch {
    // ignore stats failure
  }
}

/* ---------------- Reverse Image Search & Improved Find Similar ---------------- */

async function runReverseImageSearch(file) {
  dom.imgSearchModal.hidden = true;
  const token = ++state.requestToken;
  state.specialMode = 'image';
  state.hasMore = false;
  state.loading = true;
  state.items = [];
  state.itemById.clear();
  setupFeedStructure();
  dom.emptyContainer.hidden = true;
  dom.loadingIndicator.hidden = false;
  setSpecialThumb('', false);

  try {
    const resizedBlob = await resizeImageForSearch(file, 128);
    setSpecialThumb(URL.createObjectURL(resizedBlob), true);
    state.specialTitle = '正在以图搜图…';
    syncControlsFromState();

    const fd = new FormData();
    fd.append('file', resizedBlob, 'search.jpg');
    const res = await apiUpload('/api/search/image', fd);
    if (token !== state.requestToken) return;

    const list = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
    state.items = list;
    for (const item of list) state.itemById.set(item.id, item);
    state.specialTitle = `以图搜图结果：共找到 ${list.length} 张画面相似的吊图`;
    syncControlsFromState();
    appendCardsToFeed(list);
  } catch (err) {
    if (token !== state.requestToken) return;
    showToast(err instanceof Error ? err.message : '以图搜图失败', 'error');
    state.specialTitle = '以图搜图失败';
    syncControlsFromState();
  } finally {
    if (token === state.requestToken) {
      state.loading = false;
      dom.loadingIndicator.hidden = true;
      renderEmptyState();
    }
  }
}

function buildSimilarSummaryText(title, list) {
  if (list.length === 0) {
    return `暂未找到与「${title}」相似的吊图`;
  }
  const visualCount = list.filter((m) => (m.match_type || 'visual') === 'visual').length;
  const tagCount = list.filter((m) => m.match_type === 'tag').length;
  if (visualCount > 0 && tagCount > 0) {
    return `与「${title}」相似的吊图（共 ${list.length} 张：${visualCount} 张画面相似，${tagCount} 张标签相似）`;
  }
  if (visualCount > 0) {
    return `与「${title}」相似的吊图（共 ${visualCount} 张画面相似）`;
  }
  return `与「${title}」相似的吊图（共 ${tagCount} 张标签相似）`;
}

async function runFindSimilar(meme) {
  const token = ++state.requestToken;
  state.specialMode = 'similar';
  state.hasMore = false;
  state.loading = true;
  state.items = [];
  state.itemById.clear();

  const cover = meme.assets && meme.assets[0];
  const thumbUrl = cover ? cover.thumb_url || cover.url : '';
  const refTitle = meme.title || `#${meme.id}`;
  setSpecialThumb(thumbUrl, false);
  state.specialTitle = `正在查找与「${refTitle}」相似的吊图…`;

  setupFeedStructure();
  dom.emptyContainer.hidden = true;
  dom.loadingIndicator.hidden = false;
  syncControlsFromState();
  window.scrollTo({ top: 0, behavior: 'smooth' });

  try {
    const res = await apiGet(`/api/memes/${meme.id}/similar`);
    if (token !== state.requestToken) return;
    const list = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
    state.items = list;
    for (const item of list) state.itemById.set(item.id, item);
    state.specialTitle = buildSimilarSummaryText(refTitle, list);
    renderModeBanner();
    appendCardsToFeed(list);
  } catch (err) {
    if (token !== state.requestToken) return;
    showToast(err instanceof Error ? err.message : '查找相似吊图失败', 'error');
    state.specialTitle = `查找与「${refTitle}」相似的吊图失败`;
    renderModeBanner();
  } finally {
    if (token === state.requestToken) {
      state.loading = false;
      dom.loadingIndicator.hidden = true;
      renderEmptyState();
    }
  }
}

/* ---------------- Tag Autocomplete (`#`) & Popular Tags ---------------- */

function hideSuggest() {
  dom.tagSuggestBox.hidden = true;
  state.suggestItems = [];
  state.suggestIndex = -1;
  state.suggestTokenRange = null;
}

function renderSuggestDropdown() {
  clear(dom.tagSuggestBox);
  if (state.suggestItems.length === 0) {
    hideSuggest();
    return;
  }
  state.suggestItems.forEach((item, idx) => {
    const btn = el(
      'button',
      {
        type: 'button',
        class: idx === state.suggestIndex ? 'suggest-item is-active' : 'suggest-item',
        role: 'option',
        dataset: { suggestIdx: String(idx) },
      },
      [
        el('span', { text: `#${item.tag}` }),
        item.count !== undefined ? el('span', { class: 'suggest-item__count', text: `${item.count}` }) : null,
      ]
    );
    dom.tagSuggestBox.appendChild(btn);
  });
  dom.tagSuggestBox.hidden = false;
}

function applySuggestSelection(idx) {
  const item = state.suggestItems[idx];
  const range = state.suggestTokenRange;
  if (!item || !range) return;
  const val = dom.searchInput.value;
  const replacement = `${range.leading}${range.prefixSymbol}${item.tag} `;
  dom.searchInput.value = val.slice(0, range.start) + replacement + val.slice(range.end);
  const caret = range.start + replacement.length;
  dom.searchInput.focus();
  dom.searchInput.setSelectionRange(caret, caret);
  dom.clearSearchBtn.hidden = !dom.searchInput.value;
  hideSuggest();
}

const fetchTagSuggestions = debounce(async () => {
  const input = dom.searchInput;
  const caret = input.selectionStart ?? input.value.length;
  const before = input.value.slice(0, caret);
  const match = /(^|\s)(#|tag:)([^\s"]*)$/i.exec(before);
  if (!match) {
    hideSuggest();
    return;
  }

  const leading = match[1];
  const prefixSymbol = match[2];
  const queryPrefix = match[3];
  state.suggestTokenRange = {
    start: match.index,
    end: caret,
    leading,
    prefixSymbol,
  };

  try {
    const res = await apiGet('/api/tags/suggest', { prefix: queryPrefix });
    const rawList = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
    state.suggestItems = rawList
      .slice(0, 12)
      .map((entry) => {
        if (typeof entry === 'string') return { tag: entry };
        return { tag: String(entry.tag || ''), count: entry.count };
      })
      .filter((x) => x.tag);
    state.suggestIndex = state.suggestItems.length > 0 ? 0 : -1;
    renderSuggestDropdown();
  } catch {
    hideSuggest();
  }
}, 140);

async function togglePopularTagsDrawer() {
  const willOpen = dom.tagsDrawer.hidden;
  dom.tagsDrawer.hidden = !willOpen;
  dom.toggleTagsDrawerBtn.classList.toggle('is-active', willOpen);
  if (willOpen && !state.popularTagsLoaded) {
    clear(dom.popularTagsList);
    dom.popularTagsList.appendChild(
      el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '正在加载热门标签…' })
    );
    try {
      const list = await apiGet('/api/tags/popular', { limit: 60 });
      state.popularTagsLoaded = true;
      state.popularTagsCache = Array.isArray(list) ? list : [];
      clear(dom.popularTagsList);
      if (state.popularTagsCache.length === 0) {
        dom.popularTagsList.appendChild(
          el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '暂无热门标签' })
        );
        return;
      }
      for (const item of state.popularTagsCache) {
        dom.popularTagsList.appendChild(
          el(
            'button',
            {
              type: 'button',
              class: 'popular-tag',
              dataset: { popTag: item.tag },
            },
            [
              el('span', { text: `#${item.tag}` }),
              el('span', { class: 'popular-tag__count', text: String(item.count) }),
            ]
          )
        );
      }
    } catch {
      clear(dom.popularTagsList);
      dom.popularTagsList.appendChild(
        el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '加载热门标签失败' })
      );
    }
  }
}

function triggerSearchQuery(nextQuery) {
  const trimmed = String(nextQuery ?? '').trim();
  const prevHadQuery = Boolean(state.q);
  state.q = trimmed;
  state.specialMode = null;
  setSpecialThumb('', false);

  if (trimmed && !prevHadQuery && state.sort === 'time') {
    state.sort = 'relevance';
  } else if (!trimmed && state.sort === 'relevance') {
    state.sort = 'time';
  }

  hideSuggest();
  syncControlsFromState();
  writeStateToUrl(false);
  loadMemes(true);
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

/* ---------------- Event Listeners & Delegation ---------------- */

function bindEvents() {
  // Brand reset
  dom.brandReset.addEventListener('click', (e) => {
    e.preventDefault();
    state.q = '';
    state.sort = 'time';
    state.type = 'all';
    state.from = '';
    state.to = '';
    state.hideSensitive = false;
    state.favOnly = false;
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  // Search form & input
  dom.searchForm.addEventListener('submit', (e) => {
    e.preventDefault();
    triggerSearchQuery(dom.searchInput.value);
  });

  dom.searchInput.addEventListener('input', () => {
    dom.clearSearchBtn.hidden = !dom.searchInput.value;
    fetchTagSuggestions();
  });

  dom.searchInput.addEventListener('keydown', (e) => {
    if (!dom.tagSuggestBox.hidden && state.suggestItems.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        state.suggestIndex = (state.suggestIndex + 1) % state.suggestItems.length;
        renderSuggestDropdown();
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        state.suggestIndex = (state.suggestIndex - 1 + state.suggestItems.length) % state.suggestItems.length;
        renderSuggestDropdown();
        return;
      }
      if (e.key === 'Enter' || e.key === 'Tab') {
        if (state.suggestIndex >= 0) {
          e.preventDefault();
          applySuggestSelection(state.suggestIndex);
          return;
        }
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        hideSuggest();
      }
    }
  });

  delegate(dom.tagSuggestBox, 'click', '[data-suggest-idx]', (_e, btn) => {
    const idx = Number(btn.dataset.suggestIdx);
    if (Number.isFinite(idx)) applySuggestSelection(idx);
  });

  dom.clearSearchBtn.addEventListener('click', () => {
    dom.searchInput.value = '';
    dom.clearSearchBtn.hidden = true;
    triggerSearchQuery('');
  });

  // Syntax help popover
  dom.toggleSyntaxBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    dom.syntaxPopover.hidden = !dom.syntaxPopover.hidden;
    dom.filterPopover.hidden = true;
  });
  dom.closeSyntaxBtn.addEventListener('click', () => {
    dom.syntaxPopover.hidden = true;
  });
  delegate(dom.syntaxPopover, 'click', '[data-example]', (_e, codeEl) => {
    const ex = codeEl.dataset.example || '';
    dom.syntaxPopover.hidden = true;
    dom.searchInput.value = ex;
    triggerSearchQuery(ex);
  });

  // Public real-time status modal
  dom.openStatusBtn.addEventListener('click', openStatusModal);
  dom.closeStatusBtn.addEventListener('click', closeStatusModal);
  dom.refreshStatusBtn.addEventListener('click', () => fetchPublicStatus());
  dom.statusModal.addEventListener('click', (e) => {
    if (e.target === dom.statusModal) closeStatusModal();
  });

  // Theme toggle
  dom.themeToggleBtn.addEventListener('click', () => {
    toggleTheme();
    syncThemeUi();
  });

  // Sort pills & random reroll
  delegate(dom.sortGroup, 'click', '[data-sort]', (_e, btn) => {
    if (/** @type {HTMLButtonElement} */ (btn).disabled) return;
    const nextSort = btn.dataset.sort || 'time';
    if (nextSort === state.sort && nextSort !== 'random') return;
    state.sort = nextSort;
    if (nextSort === 'random') {
      state.seed = randomSeed();
    }
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  dom.rerollRandomBtn.addEventListener('click', () => {
    state.sort = 'random';
    state.seed = randomSeed();
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(true);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  // Quick type pills (Layer 2)
  delegate(dom.quickTypeGroup, 'click', '[data-quick-type]', (_e, btn) => {
    const nextType = btn.dataset.quickType || 'all';
    if (nextType === state.type && !state.specialMode) return;
    state.type = nextType;
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  });

  // Filter popover
  dom.toggleFilterBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    const willOpen = dom.filterPopover.hidden;
    dom.filterPopover.hidden = !willOpen;
    dom.syntaxPopover.hidden = true;
    dom.toggleFilterBtn.setAttribute('aria-expanded', String(willOpen));
  });

  const applyFiltersFromControls = () => {
    state.type = dom.filterType.value || 'all';
    state.from = dom.filterFrom.value || '';
    state.to = dom.filterTo.value || '';
    state.hideSensitive = dom.filterHideSensitive.checked;
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  };

  dom.filterType.addEventListener('change', applyFiltersFromControls);
  dom.filterFrom.addEventListener('change', applyFiltersFromControls);
  dom.filterTo.addEventListener('change', applyFiltersFromControls);
  dom.filterHideSensitive.addEventListener('change', applyFiltersFromControls);

  dom.prefShowSensitive.addEventListener('change', () => {
    state.showSensitiveDirect = dom.prefShowSensitive.checked;
    try {
      localStorage.setItem(SENSITIVE_PREF_KEY, state.showSensitiveDirect ? '1' : '0');
    } catch {
      // ignore
    }
    rerenderAllItems();
  });

  dom.resetFilterBtn.addEventListener('click', () => {
    state.type = 'all';
    state.from = '';
    state.to = '';
    state.hideSensitive = false;
    dom.filterPopover.hidden = true;
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  });

  dom.applyFilterBtn.addEventListener('click', () => {
    dom.filterPopover.hidden = true;
  });

  // View toggle
  delegate(dom.viewGroup, 'click', '[data-view]', (_e, btn) => {
    const v = btn.dataset.view === 'compact' ? 'compact' : 'card';
    if (v === state.view) return;
    state.view = v;
    try {
      localStorage.setItem(VIEW_STORAGE_KEY, v);
    } catch {
      // ignore
    }
    syncControlsFromState();
    rerenderAllItems();
    window.requestAnimationFrame(checkSentinelFill);
  });

  // Popular tags drawer
  dom.toggleTagsDrawerBtn.addEventListener('click', togglePopularTagsDrawer);
  dom.closeTagsDrawerBtn.addEventListener('click', () => {
    dom.tagsDrawer.hidden = true;
    dom.toggleTagsDrawerBtn.classList.remove('is-active');
  });
  delegate(dom.popularTagsList, 'click', '[data-pop-tag]', (_e, btn) => {
    const tag = btn.dataset.popTag || '';
    if (tag) triggerSearchQuery(`#${tag}`);
  });

  // Favorites mode toggle
  dom.toggleFavModeBtn.addEventListener('click', () => {
    state.favOnly = !state.favOnly;
    state.specialMode = null;
    setSpecialThumb('', false);
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  });

  // Mode banner & empty state actions
  delegate(dom.modeBanner, 'click', '[data-banner-action]', (_e, btn) => {
    const act = btn.dataset.bannerAction;
    if (act === 'exit-special') {
      state.specialMode = null;
      setSpecialThumb('', false);
      syncControlsFromState();
      loadMemes(true);
    } else if (act === 'exit-fav') {
      state.favOnly = false;
      syncControlsFromState();
      writeStateToUrl(false);
      loadMemes(true);
    }
  });

  delegate(dom.emptyContainer, 'click', '[data-empty-action]', (_e, btn) => {
    const act = btn.dataset.emptyAction;
    if (act === 'exit-fav') {
      state.favOnly = false;
      syncControlsFromState();
      writeStateToUrl(false);
      loadMemes(true);
    } else if (act === 'open-status') {
      openStatusModal();
    } else if (act === 'reload') {
      loadInitialMeta();
      fetchPublicStatus();
      loadMemes(true);
    } else if (act === 'reset-all') {
      state.q = '';
      state.sort = 'time';
      state.type = 'all';
      state.from = '';
      state.to = '';
      state.hideSensitive = false;
      state.favOnly = false;
      state.specialMode = null;
      setSpecialThumb('', false);
      syncControlsFromState();
      writeStateToUrl(false);
      loadMemes(true);
    }
  });

  // Feed card delegated actions
  delegate(dom.feedContainer, 'click', '[data-card-action]', async (e, target) => {
    const action = target.dataset.cardAction;

    if (action === 'tag') {
      e.stopPropagation();
      closeAllMoreMenus();
      const tag = target.dataset.tag || '';
      if (tag) triggerSearchQuery(`#${tag}`);
      return;
    }

    if (action === 'toggle-more') {
      e.stopPropagation();
      const wrap = target.closest('.card-more-wrap');
      const menu = wrap ? /** @type {HTMLElement | null} */ (wrap.querySelector('.card-more-menu')) : null;
      if (menu) {
        const willOpen = menu.hidden;
        closeAllMoreMenus(menu);
        menu.hidden = !willOpen;
      }
      return;
    }

    const id = Number(target.dataset.id);
    const meme = state.itemById.get(id);
    if (!meme) return;

    if (action === 'reveal') {
      e.stopPropagation();
      state.revealedIds.add(id);
      const card = target.closest('.meme-card');
      if (card) {
        const img = card.querySelector('.meme-media__img');
        if (img) img.classList.remove('is-blurred');
      }
      target.hidden = true;
      return;
    }

    if (action === 'toggle-gif') {
      e.stopPropagation();
      const card = target.closest('.meme-card');
      const img = card ? /** @type {HTMLImageElement | null} */ (card.querySelector('.meme-media__img')) : null;
      if (img && img.dataset.animSrc) {
        const playing = img.dataset.playing === '1';
        img.src = playing ? img.dataset.staticSrc || img.src : img.dataset.animSrc;
        img.dataset.playing = playing ? '0' : '1';
      }
      return;
    }

    if (action === 'copy-img') {
      e.stopPropagation();
      closeAllMoreMenus();
      if (meme.assets && meme.assets[0]) {
        try {
          await copyAssetImage(meme.assets[0]);
        } catch (err) {
          showToast(err instanceof Error ? err.message : '复制图片失败', 'error');
        }
      }
      return;
    }

    if (action === 'copy-text') {
      e.stopPropagation();
      closeAllMoreMenus();
      const ok = await copyText(meme.text_content || meme.title || '');
      showToast(ok ? '图中文字已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }

    if (action === 'stitch-copy' || action === 'stitch-download') {
      e.stopPropagation();
      closeAllMoreMenus();
      if (Array.isArray(meme.assets) && meme.assets.length > 1) {
        try {
          await stitchAndOutput(meme.assets, {
            mode: action === 'stitch-download' ? 'download' : 'copy',
            filename: `meme-${meme.id}-long.png`,
          });
        } catch (err) {
          showToast(err instanceof Error ? err.message : '拼接长图失败', 'error');
        }
      }
      return;
    }

    if (action === 'download') {
      e.stopPropagation();
      closeAllMoreMenus();
      if (meme.assets && meme.assets[0]) {
        downloadUrl(meme.assets[0].url);
      }
      return;
    }

    if (action === 'fav') {
      e.stopPropagation();
      closeAllMoreMenus();
      if (state.favorites.has(id)) {
        state.favorites.delete(id);
        target.classList.remove('is-fav');
        clear(target);
        target.append(createSvgIcon('star', 14), '加入收藏');
        showToast('已移出收藏夹', 'info');
      } else {
        state.favorites.add(id);
        target.classList.add('is-fav');
        clear(target);
        target.append(createSvgIcon('star-filled', 14), '取消收藏');
        showToast('已加入收藏夹', 'success');
      }
      saveFavorites(state.favorites);
      syncFavBadge();
      if (state.favOnly && !state.favorites.has(id)) {
        loadMemes(true);
      }
      return;
    }

    if (action === 'share') {
      e.stopPropagation();
      closeAllMoreMenus();
      const sharePath = meme.share_url || `/m/${meme.id}`;
      const absUrl = new URL(sharePath, window.location.origin).href;
      const ok = await copyText(absUrl);
      showToast(ok ? '分享链接已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }

    if (action === 'similar') {
      e.stopPropagation();
      closeAllMoreMenus();
      runFindSimilar(meme);
      return;
    }

    if (action === 'open') {
      const rawEl = e.target instanceof Element ? e.target : null;
      if (rawEl && rawEl.closest('.sensitive-overlay')) return;
      closeAllMoreMenus();
      openLightbox(meme, {
        initialIndex: 0,
        revealed: isMemeRevealed(meme),
        allowDirectSensitive: state.showSensitiveDirect,
        highlightTerms: extractHighlightTerms(state.q),
        onTagClick: (tag) => triggerSearchQuery(`#${tag}`),
        onFindSimilar: (m) => runFindSimilar(m),
        onReveal: (memeId) => {
          state.revealedIds.add(memeId);
          const card = dom.feedContainer.querySelector(`[data-meme-id="${memeId}"]`);
          if (card) {
            const img = card.querySelector('.meme-media__img');
            const gate = card.querySelector('.sensitive-overlay');
            if (img) img.classList.remove('is-blurred');
            if (gate) /** @type {HTMLElement} */ (gate).hidden = true;
          }
        },
      });
    }
  });

  // Animated GIF preview on mouse hover
  dom.feedContainer.addEventListener(
    'pointerenter',
    (e) => {
      if (e.pointerType !== 'mouse') return;
      const card = e.target instanceof Element ? e.target.closest('.meme-card') : null;
      if (!card) return;
      const img = /** @type {HTMLImageElement | null} */ (card.querySelector('.meme-media__img'));
      if (!img || !img.dataset.animSrc || img.classList.contains('is-blurred')) return;
      if (img.src !== img.dataset.animSrc) {
        img.src = img.dataset.animSrc;
      }
    },
    true
  );

  dom.feedContainer.addEventListener(
    'pointerleave',
    (e) => {
      if (e.pointerType !== 'mouse') return;
      const card = e.target instanceof Element ? e.target.closest('.meme-card') : null;
      if (!card) return;
      const related = e.relatedTarget instanceof Node ? e.relatedTarget : null;
      if (related && card.contains(related)) return;
      const img = /** @type {HTMLImageElement | null} */ (card.querySelector('.meme-media__img'));
      if (!img || !img.dataset.animSrc || img.dataset.playing === '1') return;
      if (img.dataset.staticSrc) {
        img.src = img.dataset.staticSrc;
      }
    },
    true
  );

  // Reverse Image Search Modal & Drag/Paste
  dom.openImgSearchBtn.addEventListener('click', () => {
    dom.imgSearchModal.hidden = false;
    dom.imgSearchDropzone.focus();
  });
  dom.closeImgSearchBtn.addEventListener('click', () => {
    dom.imgSearchModal.hidden = true;
  });
  dom.imgSearchModal.addEventListener('click', (e) => {
    if (e.target === dom.imgSearchModal) dom.imgSearchModal.hidden = true;
  });
  dom.imgSearchDropzone.addEventListener('click', () => {
    dom.imgSearchFileInput.click();
  });
  dom.imgSearchFileInput.addEventListener('change', () => {
    const file = dom.imgSearchFileInput.files && dom.imgSearchFileInput.files[0];
    dom.imgSearchFileInput.value = '';
    if (file) runReverseImageSearch(file);
  });

  const bindDropTarget = (targetEl) => {
    targetEl.addEventListener('dragover', (e) => {
      e.preventDefault();
      dom.imgSearchDropzone.classList.add('is-dragover');
    });
    targetEl.addEventListener('dragleave', () => {
      dom.imgSearchDropzone.classList.remove('is-dragover');
    });
    targetEl.addEventListener('drop', (e) => {
      e.preventDefault();
      dom.imgSearchDropzone.classList.remove('is-dragover');
      const files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length > 0 && files[0].type.startsWith('image/')) {
        runReverseImageSearch(files[0]);
      }
    });
  };
  bindDropTarget(dom.imgSearchDropzone);
  bindDropTarget(dom.searchForm);

  // Paste image for reverse search
  document.addEventListener('paste', (e) => {
    const items = e.clipboardData && e.clipboardData.items;
    if (!items) return;
    for (const item of items) {
      if (item.type.startsWith('image/')) {
        const file = item.getAsFile();
        if (file) {
          e.preventDefault();
          runReverseImageSearch(file);
          return;
        }
      }
    }
  });

  // Close popovers & card menus when clicking outside
  document.addEventListener('click', (e) => {
    const t = /** @type {Node} */ (e.target);
    if (!dom.searchArea.contains(t)) {
      hideSuggest();
      dom.syntaxPopover.hidden = true;
    }
    if (!dom.filterAnchor.contains(t)) {
      dom.filterPopover.hidden = true;
      dom.toggleFilterBtn.setAttribute('aria-expanded', 'false');
    }
    const elTarget = t instanceof Element ? t : null;
    if (!elTarget || !elTarget.closest('.card-more-wrap')) {
      closeAllMoreMenus();
    }
  });

  // Keyboard shortcuts (`/` and `Ctrl+K` / `Meta+K` focus search; `Esc` closes popovers/modals)
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      dom.searchInput.focus();
      dom.searchInput.select();
      return;
    }
    if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const active = document.activeElement;
      const isEditable =
        active instanceof HTMLInputElement ||
        active instanceof HTMLTextAreaElement ||
        active instanceof HTMLSelectElement ||
        (active instanceof HTMLElement && active.isContentEditable);
      if (!isEditable && !document.querySelector('.ms-lightbox') && !state.statusModalOpen && dom.imgSearchModal.hidden) {
        e.preventDefault();
        dom.searchInput.focus();
        dom.searchInput.select();
      }
      return;
    }
    if (e.key === 'Escape') {
      hideSuggest();
      closeAllMoreMenus();
      dom.syntaxPopover.hidden = true;
      dom.filterPopover.hidden = true;
      dom.imgSearchModal.hidden = true;
      closeStatusModal();
    }
  });

  // Visibility-aware status polling pause/resume
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (state.statusTimer !== null) {
        window.clearTimeout(state.statusTimer);
        state.statusTimer = null;
      }
    } else {
      fetchPublicStatus().then(scheduleStatusPoll);
    }
  });

  // Window resize -> redistribute masonry columns for BOTH card and compact views (Round 3 §1)
  window.addEventListener(
    'resize',
    debounce(() => {
      const nextCols = computeMasonryCols();
      if (nextCols !== state.colCount && state.items.length > 0) {
        rerenderAllItems();
      }
    }, 150)
  );

  // Back to top button
  window.addEventListener(
    'scroll',
    () => {
      dom.backToTopBtn.hidden = window.scrollY < 420;
    },
    { passive: true }
  );
  dom.backToTopBtn.addEventListener('click', () => {
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  // Browser back/forward navigation
  window.addEventListener('popstate', () => {
    readStateFromUrl();
    syncControlsFromState();
    loadMemes(true);
  });

  // IntersectionObserver for infinite scroll
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting && !state.loading && state.hasMore && !state.specialMode) {
          loadMemes(false);
        }
      }
    },
    { rootMargin: '420px 0px' }
  );
  observer.observe(dom.scrollSentinel);
}

/* ---------------- Bootstrap ---------------- */

function bootstrap() {
  initTheme();
  syncThemeUi();
  readStateFromUrl();
  syncControlsFromState();
  setupFeedStructure();
  bindEvents();
  loadInitialMeta();
  loadMemes(true);
  fetchPublicStatus().then(scheduleStatusPoll);
}

bootstrap();
