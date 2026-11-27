/**
 * Public Meme Search frontend (`templates/index.html` + `static/js/app.js`).
 * Implements Spec 19.1–19.11:
 * - Masonry layout with thumbnail aspect-ratio placeholders + IntersectionObserver infinite scroll (fixes B-34/35/36)
 * - Card & Compact views, badges (multi-image, GIF hover/tap preview, long image), Spoiler/NSFW blur gates
 * - Search syntax help, `#` tag autocomplete, substring highlighting, URL state sync + history popstate
 * - Random sort with deterministic seed + "换一批" (fixes B-33)
 * - Reverse image search (128px JPEG resize) & Find Similar
 * - LocalStorage favorites (`ids` filter), popular tags drawer, keyboard shortcuts (`/` & `Ctrl+K`), empty/init states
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
} from './shared/dom.js';
import { formatLocalTime, formatRelativeTime } from './shared/format.js';
import {
  copyAssetImage,
  copyText,
  downloadUrl,
  stitchAndOutput,
  resizeImageForSearch,
} from './shared/clipboard.js';
import { openLightbox } from './shared/lightbox.js';

const PAGE_SIZE = 30;
const FAV_STORAGE_KEY = 'ms_favorites';
const VIEW_STORAGE_KEY = 'ms_view_mode';
const SENSITIVE_PREF_KEY = 'ms_show_sensitive';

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
  sourceId: '',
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

  // Masonry state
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
};

// DOM References
const dom = {
  brandReset: qs('#brandReset'),
  totalCountBadge: qs('#totalCountBadge'),
  mobileMenuBtn: qs('#mobileMenuBtn'),
  headerToolbar: qs('#headerToolbar'),
  searchArea: qs('#searchArea'),
  searchForm: qs('#searchForm'),
  searchInput: /** @type {HTMLInputElement} */ (qs('#searchInput')),
  clearSearchBtn: qs('#clearSearchBtn'),
  openImgSearchBtn: qs('#openImgSearchBtn'),
  toggleSyntaxBtn: qs('#toggleSyntaxBtn'),
  closeSyntaxBtn: qs('#closeSyntaxBtn'),
  syntaxPopover: qs('#syntaxPopover'),
  tagSuggestBox: qs('#tagSuggestBox'),

  sortGroup: qs('#sortGroup'),
  sortRelevanceBtn: /** @type {HTMLButtonElement} */ (qs('#sortRelevanceBtn')),
  rerollRandomBtn: qs('#rerollRandomBtn'),

  filterAnchor: qs('#filterAnchor'),
  toggleFilterBtn: qs('#toggleFilterBtn'),
  filterCountBadge: qs('#filterCountBadge'),
  filterPopover: qs('#filterPopover'),
  filterType: /** @type {HTMLSelectElement} */ (qs('#filterType')),
  filterSource: /** @type {HTMLSelectElement} */ (qs('#filterSource')),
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
  themeToggleBtn: qs('#themeToggleBtn'),

  modeBanner: qs('#modeBanner'),
  feedContainer: qs('#feedContainer'),
  emptyContainer: qs('#emptyContainer'),
  loadingIndicator: qs('#loadingIndicator'),
  scrollSentinel: qs('#scrollSentinel'),

  imgSearchModal: qs('#imgSearchModal'),
  imgSearchDropzone: qs('#imgSearchDropzone'),
  imgSearchFileInput: /** @type {HTMLInputElement} */ (qs('#imgSearchFileInput')),
  closeImgSearchBtn: qs('#closeImgSearchBtn'),
  backToTopBtn: qs('#backToTopBtn'),
};

/* ---------------- URL State Sync ---------------- */

function readStateFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const q = (params.get('q') || '').trim();
  const rawSort = params.get('sort') || '';
  const type = params.get('type') || 'all';
  const sourceId = params.get('source_id') || '';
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
  state.sourceId = sourceId;
  state.from = from;
  state.to = to;
  state.hideSensitive = hideSensitive;
  state.favOnly = favOnly;
  state.specialMode = null;
}

function writeStateToUrl(replace = false) {
  if (state.specialMode) return;
  const params = new URLSearchParams();
  if (state.q) params.set('q', state.q);
  const defaultSort = state.q ? 'relevance' : 'time';
  if (state.sort !== defaultSort) params.set('sort', state.sort);
  if (state.sort === 'random') params.set('seed', state.seed);
  if (state.type && state.type !== 'all') params.set('type', state.type);
  if (state.sourceId) params.set('source_id', state.sourceId);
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
  dom.themeToggleBtn.textContent = getResolvedTheme() === 'dark' ? '浅色主题' : '深色主题';
}

function syncFavBadge() {
  const count = state.favorites.size;
  if (dom.favCountBadge) {
    dom.favCountBadge.textContent = String(count);
    dom.favCountBadge.hidden = count === 0;
  }
  if (dom.toggleFavModeBtn) {
    dom.toggleFavModeBtn.classList.toggle('is-active', state.favOnly);
    const labelSpan = dom.toggleFavModeBtn.querySelector('span');
    if (labelSpan) labelSpan.textContent = state.favOnly ? '★ 收藏夹' : '☆ 收藏';
  }
}

function syncControlsFromState() {
  dom.searchInput.value = state.q;
  dom.clearSearchBtn.hidden = !state.q;

  // Sort buttons
  dom.sortRelevanceBtn.disabled = !state.q;
  qsa('[data-sort]', dom.sortGroup).forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-sort') === state.sort);
  });
  dom.rerollRandomBtn.hidden = state.sort !== 'random' || Boolean(state.specialMode);

  // View buttons
  qsa('[data-view]', dom.viewGroup).forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-view') === state.view);
  });

  // Filters
  dom.filterType.value = state.type;
  dom.filterSource.value = state.sourceId;
  dom.filterFrom.value = state.from;
  dom.filterTo.value = state.to;
  dom.filterHideSensitive.checked = state.hideSensitive;
  dom.prefShowSensitive.checked = state.showSensitiveDirect;

  let activeFilterCount = 0;
  if (state.type !== 'all') activeFilterCount += 1;
  if (state.sourceId) activeFilterCount += 1;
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
        el('span', { text: `★ 当前正在浏览本地收藏夹（共收藏 ${state.favorites.size} 张）` }),
      ]),
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { bannerAction: 'exit-fav' },
        text: '显示全部梗图',
      })
    );
    dom.modeBanner.hidden = false;
    return;
  }

  dom.modeBanner.hidden = true;
}

/* ---------------- Masonry & Grid Rendering ---------------- */

function computeMasonryCols() {
  const w = dom.feedContainer.clientWidth || window.innerWidth;
  if (w >= 1460) return 5;
  if (w >= 1140) return 4;
  if (w >= 800) return 3;
  if (w >= 430) return 2;
  return 1;
}

function setupFeedStructure() {
  clear(dom.feedContainer);
  if (state.view === 'compact') {
    const grid = el('div', { class: 'compact-grid', id: 'compactGrid' });
    dom.feedContainer.appendChild(grid);
    state.colCount = 0;
    state.colEls = [];
    state.colHeights = [];
    return;
  }

  const cols = computeMasonryCols();
  state.colCount = cols;
  state.colEls = [];
  state.colHeights = new Array(cols).fill(0);

  const masonry = el('div', { class: 'masonry' });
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
  const ratio = Math.min(Math.max(h / w, 0.25), 2.4);
  let extra = 0.36;
  if (meme.text_content) extra += 0.16;
  if (meme.description) extra += 0.18;
  if (Array.isArray(meme.tags) && meme.tags.length > 0) extra += 0.12;
  return ratio + extra;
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

  // Badges (Spec 19.6 & 19.9)
  const badges = [];
  const imgCount = meme.image_count || assets.length;
  if (imgCount > 1) {
    badges.push(el('span', { class: 'meme-badge', text: `📚 ${imgCount}` }));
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
    badges.push(el('span', { class: 'meme-badge', text: '📜 长图' }));
  }
  if (meme.distance !== undefined && meme.distance !== null) {
    badges.push(el('span', { class: 'meme-badge meme-badge--dist', text: `距离 ${meme.distance}` }));
  }

  const imgEl = el('img', {
    class: revealed ? 'meme-media__img' : 'meme-media__img is-blurred',
    src: staticSrc,
    alt: meme.title || `梗图 #${meme.id}`,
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

  // Hover quick action buttons (Spec 19.4 & 19.5)
  const quickBtns = [
    el('button', {
      type: 'button',
      class: 'quick-btn',
      dataset: { cardAction: 'copy-img', id: String(meme.id) },
      title: '复制图片',
      text: '📋',
    }),
  ];

  if (meme.text_content) {
    quickBtns.push(
      el('button', {
        type: 'button',
        class: 'quick-btn',
        dataset: { cardAction: 'copy-text', id: String(meme.id) },
        title: '复制图中文字',
        text: '文',
      })
    );
  }

  if (imgCount > 1) {
    quickBtns.push(
      el('button', {
        type: 'button',
        class: 'quick-btn',
        dataset: { cardAction: 'stitch', id: String(meme.id) },
        title: '拼成长图并复制',
        text: '拼',
      })
    );
  }

  quickBtns.push(
    el('button', {
      type: 'button',
      class: 'quick-btn',
      dataset: { cardAction: 'download', id: String(meme.id) },
      title: '下载原图',
      text: '⬇',
    }),
    el('button', {
      type: 'button',
      class: isFav ? 'quick-btn is-fav' : 'quick-btn',
      dataset: { cardAction: 'fav', id: String(meme.id) },
      title: isFav ? '取消收藏' : '加入收藏',
      text: isFav ? '★' : '☆',
    }),
    el('button', {
      type: 'button',
      class: 'quick-btn',
      dataset: { cardAction: 'share', id: String(meme.id) },
      title: '复制分享页链接',
      text: '🔗',
    }),
    el('button', {
      type: 'button',
      class: 'quick-btn',
      dataset: { cardAction: 'similar', id: String(meme.id) },
      title: '找相似梗图',
      text: '≈',
    })
  );

  mediaChildren.push(el('div', { class: 'meme-hover-bar' }, quickBtns));

  if (state.view === 'compact') {
    mediaChildren.push(
      el('div', { class: 'compact-caption' }, [
        el('span', { class: 'compact-caption__title', text: meme.title || `#${meme.id}` }),
      ])
    );
  }

  const mediaWrap = el(
    'div',
    {
      class: 'meme-media',
      style: state.view === 'card' ? { aspectRatio: `${w} / ${clampedH}` } : undefined,
      dataset: { cardAction: 'open', id: String(meme.id) },
    },
    mediaChildren
  );

  if (state.view === 'compact') {
    return el(
      'article',
      { class: 'meme-card meme-card--compact', dataset: { memeId: String(meme.id) } },
      [mediaWrap]
    );
  }

  // Full Card Body (Spec 19.4)
  const bodyChildren = [];
  bodyChildren.push(
    el('div', { class: 'meme-head' }, [
      el('h3', { class: 'meme-title' }, [highlightText(meme.title || `#${meme.id}`, terms)]),
      el('time', {
        class: 'meme-time',
        datetime: meme.posted_at || '',
        title: formatLocalTime(meme.posted_at, { seconds: true }),
        text: formatRelativeTime(meme.posted_at),
      }),
    ])
  );

  if (meme.text_content) {
    bodyChildren.push(
      el(
        'div',
        {
          class: 'meme-ocr is-collapsed',
          dataset: { cardAction: 'toggle-ocr' },
          title: '点击展开/收起图中文字',
        },
        [highlightText(meme.text_content, terms)]
      )
    );
  }

  if (meme.description) {
    bodyChildren.push(
      el('p', { class: 'meme-desc' }, [highlightText(meme.description, terms)])
    );
  }

  const footChildren = [];
  if (Array.isArray(meme.tags)) {
    for (const tag of meme.tags) {
      footChildren.push(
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
    }
  }

  const sourceHref = meme.discord_url || meme.original_url;
  if (sourceHref) {
    footChildren.push(
      el('a', {
        class: 'meme-source-link',
        href: sourceHref,
        target: '_blank',
        rel: 'noopener noreferrer',
        title: meme.source && meme.source.name ? `来源：${meme.source.name}` : '打开原始链接',
        text: meme.discord_url ? '原帖 ↗' : '原链 ↗',
      })
    );
  }

  if (footChildren.length > 0) {
    bodyChildren.push(el('div', { class: 'meme-foot' }, footChildren));
  }

  return el(
    'article',
    { class: 'meme-card', dataset: { memeId: String(meme.id) } },
    [mediaWrap, el('div', { class: 'meme-body' }, bodyChildren)]
  );
}

function appendCardsToFeed(memes) {
  const terms = extractHighlightTerms(state.q);
  if (state.view === 'compact') {
    const grid = qs('#compactGrid', dom.feedContainer);
    if (!grid) return;
    const frag = document.createDocumentFragment();
    for (const meme of memes) {
      frag.appendChild(buildMemeCard(meme, terms));
    }
    grid.appendChild(frag);
    return;
  }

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
        el('p', { class: 'empty-box__desc', text: '浏览梗图时点击卡片右下角的 ☆ 即可收藏到本地浏览器。' }),
        el('button', {
          type: 'button',
          class: 'ms-btn ms-btn--primary',
          dataset: { emptyAction: 'exit-fav' },
          text: '返回浏览全部梗图',
        }),
      ])
    );
    return;
  }

  const hasQueryOrFilter =
    Boolean(state.q) ||
    state.type !== 'all' ||
    Boolean(state.sourceId) ||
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
          text: '后台正在抓取或使用 AI 分析梗图，分析成功的梗图会自动展示在这里。',
        }),
        el('button', {
          type: 'button',
          class: 'ms-btn',
          dataset: { emptyAction: 'reload' },
          text: '刷新看看',
        }),
      ])
    );
    return;
  }

  dom.emptyContainer.appendChild(
    el('div', { class: 'empty-box' }, [
      el('h2', { class: 'empty-box__title', text: '没有找到匹配的梗图' }),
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
      source_id: state.sourceId || undefined,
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
    showToast(err instanceof Error ? err.message : '加载梗图失败', 'error');
    state.hasMore = false;
  } finally {
    if (token === state.requestToken) {
      state.loading = false;
      dom.loadingIndicator.hidden = true;
      renderEmptyState();
      // Fix B-34: continue loading if first page did not fill the viewport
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
    // ignore stats failure on initial load
  }

  try {
    const sources = await apiGet('/api/sources');
    if (Array.isArray(sources)) {
      clear(dom.filterSource);
      dom.filterSource.appendChild(el('option', { value: '', text: '全部来源' }));
      for (const src of sources) {
        dom.filterSource.appendChild(el('option', { value: String(src.id), text: src.name || `#${src.id}` }));
      }
      dom.filterSource.value = state.sourceId;
    }
  } catch {
    // ignore sources failure
  }
}

/* ---------------- Reverse Image Search & Find Similar ---------------- */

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

  if (state.specialThumbUrl) {
    URL.revokeObjectURL(state.specialThumbUrl);
    state.specialThumbUrl = '';
  }

  try {
    const resizedBlob = await resizeImageForSearch(file, 128);
    state.specialThumbUrl = URL.createObjectURL(resizedBlob);
    state.specialTitle = '正在以图搜图…';
    syncControlsFromState();

    const fd = new FormData();
    fd.append('file', resizedBlob, 'search.jpg');
    const res = await apiUpload('/api/search/image', fd);
    if (token !== state.requestToken) return;

    const list = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
    state.items = list;
    for (const item of list) state.itemById.set(item.id, item);
    state.specialTitle = `以图搜图结果：共找到 ${list.length} 张相似梗图（距离 ≤ 12）`;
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

async function runFindSimilar(meme) {
  const token = ++state.requestToken;
  state.specialMode = 'similar';
  state.hasMore = false;
  state.loading = true;
  state.items = [];
  state.itemById.clear();
  if (state.specialThumbUrl) {
    URL.revokeObjectURL(state.specialThumbUrl);
    state.specialThumbUrl = '';
  }
  const cover = meme.assets && meme.assets[0];
  const thumbUrl = cover ? cover.thumb_url || cover.url : '';
  state.specialTitle = `正在查找与「${meme.title || `#${meme.id}`}」相似的梗图…`;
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
    state.specialTitle = `与「${meme.title || `#${meme.id}`}」相似的梗图（共 ${list.length} 张）`;
    if (thumbUrl) {
      // Non-blob URL, safe to display directly
      clear(dom.modeBanner);
      dom.modeBanner.append(
        el('div', { class: 'mode-banner__info' }, [
          el('img', { class: 'mode-banner__thumb', src: thumbUrl, alt: meme.title || '' }),
          el('span', { text: state.specialTitle }),
        ]),
        el('button', {
          type: 'button',
          class: 'ms-btn',
          dataset: { bannerAction: 'exit-special' },
          text: '返回常规浏览',
        })
      );
      dom.modeBanner.hidden = false;
    } else {
      renderModeBanner();
    }
    appendCardsToFeed(list);
  } catch (err) {
    if (token !== state.requestToken) return;
    showToast(err instanceof Error ? err.message : '查找相似梗图失败', 'error');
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
    state.suggestItems = rawList.slice(0, 12).map((entry) => {
      if (typeof entry === 'string') return { tag: entry };
      return { tag: String(entry.tag || ''), count: entry.count };
    }).filter((x) => x.tag);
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
    dom.popularTagsList.appendChild(el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '正在加载热门标签…' }));
    try {
      const list = await apiGet('/api/tags/popular', { limit: 60 });
      state.popularTagsLoaded = true;
      state.popularTagsCache = Array.isArray(list) ? list : [];
      clear(dom.popularTagsList);
      if (state.popularTagsCache.length === 0) {
        dom.popularTagsList.appendChild(el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '暂无热门标签' }));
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
      dom.popularTagsList.appendChild(el('span', { style: { color: 'var(--text-muted)', fontSize: '0.85rem' }, text: '加载热门标签失败' }));
    }
  }
}

function triggerSearchQuery(nextQuery) {
  const trimmed = String(nextQuery ?? '').trim();
  const prevHadQuery = Boolean(state.q);
  state.q = trimmed;
  state.specialMode = null;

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
    state.sourceId = '';
    state.from = '';
    state.to = '';
    state.hideSensitive = false;
    state.favOnly = false;
    state.specialMode = null;
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  // Mobile menu collapse
  dom.mobileMenuBtn.addEventListener('click', () => {
    const open = dom.headerToolbar.classList.toggle('is-open');
    dom.mobileMenuBtn.setAttribute('aria-expanded', String(open));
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

  // Sort buttons & random reroll
  delegate(dom.sortGroup, 'click', '[data-sort]', (_e, btn) => {
    if (/** @type {HTMLButtonElement} */ (btn).disabled) return;
    const nextSort = btn.dataset.sort || 'time';
    if (nextSort === state.sort && nextSort !== 'random') return;
    state.sort = nextSort;
    if (nextSort === 'random') {
      state.seed = randomSeed();
    }
    state.specialMode = null;
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  dom.rerollRandomBtn.addEventListener('click', () => {
    state.sort = 'random';
    state.seed = randomSeed();
    state.specialMode = null;
    syncControlsFromState();
    writeStateToUrl(true);
    loadMemes(true);
    window.scrollTo({ top: 0, behavior: 'smooth' });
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
    state.sourceId = dom.filterSource.value || '';
    state.from = dom.filterFrom.value || '';
    state.to = dom.filterTo.value || '';
    state.hideSensitive = dom.filterHideSensitive.checked;
    state.specialMode = null;
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  };

  dom.filterType.addEventListener('change', applyFiltersFromControls);
  dom.filterSource.addEventListener('change', applyFiltersFromControls);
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
    state.sourceId = '';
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
    syncControlsFromState();
    writeStateToUrl(false);
    loadMemes(true);
  });

  // Theme toggle
  dom.themeToggleBtn.addEventListener('click', () => {
    toggleTheme();
    syncThemeUi();
  });

  // Mode banner & empty state actions
  delegate(dom.modeBanner, 'click', '[data-banner-action]', (_e, btn) => {
    const act = btn.dataset.bannerAction;
    if (act === 'exit-special') {
      state.specialMode = null;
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
    } else if (act === 'reload') {
      loadInitialMeta();
      loadMemes(true);
    } else if (act === 'reset-all') {
      state.q = '';
      state.sort = 'time';
      state.type = 'all';
      state.sourceId = '';
      state.from = '';
      state.to = '';
      state.hideSensitive = false;
      state.favOnly = false;
      state.specialMode = null;
      syncControlsFromState();
      writeStateToUrl(false);
      loadMemes(true);
    }
  });

  // Feed card delegated actions
  delegate(dom.feedContainer, 'click', '[data-card-action]', async (e, target) => {
    const action = target.dataset.cardAction;
    if (action === 'toggle-ocr') {
      e.stopPropagation();
      target.classList.toggle('is-collapsed');
      return;
    }
    if (action === 'tag') {
      e.stopPropagation();
      const tag = target.dataset.tag || '';
      if (tag) triggerSearchQuery(`#${tag}`);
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
      const ok = await copyText(meme.text_content || meme.title || '');
      showToast(ok ? '图中文字已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }

    if (action === 'stitch') {
      e.stopPropagation();
      if (Array.isArray(meme.assets) && meme.assets.length > 1) {
        try {
          await stitchAndOutput(meme.assets, { mode: 'copy', filename: `meme-${meme.id}-long.png` });
        } catch (err) {
          showToast(err instanceof Error ? err.message : '拼接长图失败', 'error');
        }
      }
      return;
    }

    if (action === 'download') {
      e.stopPropagation();
      if (meme.assets && meme.assets[0]) {
        downloadUrl(meme.assets[0].url);
      }
      return;
    }

    if (action === 'fav') {
      e.stopPropagation();
      if (state.favorites.has(id)) {
        state.favorites.delete(id);
        target.classList.remove('is-fav');
        target.textContent = '☆';
        target.title = '加入收藏';
      } else {
        state.favorites.add(id);
        target.classList.add('is-fav');
        target.textContent = '★';
        target.title = '取消收藏';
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
      const sharePath = meme.share_url || `/m/${meme.id}`;
      const absUrl = new URL(sharePath, window.location.origin).href;
      const ok = await copyText(absUrl);
      showToast(ok ? '分享链接已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }

    if (action === 'similar') {
      e.stopPropagation();
      runFindSimilar(meme);
      return;
    }

    if (action === 'open') {
      // Ignore clicks originating on inner buttons/links
      const rawEl = e.target instanceof Element ? e.target : null;
      if (rawEl && rawEl.closest('.meme-hover-bar, .sensitive-overlay')) return;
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

  // Animated GIF preview on mouse hover (Spec 19.6)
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

  // Close popovers when clicking outside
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
  });

  // Keyboard shortcuts (`/` and `Ctrl+K` / `Meta+K` focus search; `Esc` closes popovers)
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
      if (!isEditable && !document.querySelector('.ms-lightbox')) {
        e.preventDefault();
        dom.searchInput.focus();
        dom.searchInput.select();
      }
      return;
    }
    if (e.key === 'Escape') {
      hideSuggest();
      dom.syntaxPopover.hidden = true;
      dom.filterPopover.hidden = true;
      dom.imgSearchModal.hidden = true;
    }
  });

  // Window resize -> redistribute masonry columns if column count changed
  window.addEventListener(
    'resize',
    debounce(() => {
      if (state.view === 'card') {
        const nextCols = computeMasonryCols();
        if (nextCols !== state.colCount && state.items.length > 0) {
          rerenderAllItems();
        }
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
}

bootstrap();
