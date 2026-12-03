/**
 * Shared DOM helpers: XSS-safe escaping, element creation, event delegation,
 * search term highlighting, toast notifications, confirm modal, and theme state.
 */

const HTML_ESCAPE_MAP = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

const THEME_STORAGE_KEY = 'ms_theme';

/**
 * Escape arbitrary value for safe HTML insertion when needed.
 * Prefer `el()` / `textContent` for DOM construction.
 * @param {unknown} value
 * @returns {string}
 */
export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch]);
}

/**
 * Append child value(s) safely (strings become Text nodes).
 * @param {Node} parent
 * @param {unknown} child
 */
export function appendChildren(parent, child) {
  if (child === null || child === undefined || child === false) return;
  if (Array.isArray(child)) {
    for (const item of child) appendChildren(parent, item);
    return;
  }
  if (child instanceof Node) {
    parent.appendChild(child);
    return;
  }
  parent.appendChild(document.createTextNode(String(child)));
}

/**
 * Create a DOM element safely without inline event attributes (SEC-07).
 * @template {keyof HTMLElementTagNameMap} K
 * @param {K} tag
 * @param {Record<string, any>} [attrs]
 * @param {unknown} [children]
 * @returns {HTMLElementTagNameMap[K]}
 */
export function el(tag, attrs = {}, children = undefined) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === 'object') {
    for (const [key, val] of Object.entries(attrs)) {
      if (val === undefined || val === null || val === false) continue;
      if (key.toLowerCase().startsWith('on')) {
        throw new Error(`Inline event handler "${key}" is forbidden by SEC-07`);
      }
      if (key === 'class' || key === 'className') {
        node.className = Array.isArray(val) ? val.filter(Boolean).join(' ') : String(val);
      } else if (key === 'text') {
        node.textContent = String(val);
      } else if (key === 'dataset' && typeof val === 'object') {
        for (const [dk, dv] of Object.entries(val)) {
          if (dv !== undefined && dv !== null) {
            node.dataset[dk] = String(dv);
          }
        }
      } else if (key === 'style' && typeof val === 'object') {
        Object.assign(node.style, val);
      } else if (
        key === 'disabled' ||
        key === 'checked' ||
        key === 'hidden' ||
        key === 'selected' ||
        key === 'readOnly' ||
        key === 'readonly' ||
        key === 'required' ||
        key === 'multiple'
      ) {
        const prop = key === 'readonly' ? 'readOnly' : key;
        /** @type {any} */ (node)[prop] = Boolean(val);
      } else if (key === 'value' && ('value' in node)) {
        /** @type {any} */ (node).value = String(val);
      } else {
        node.setAttribute(key, val === true ? '' : String(val));
      }
    }
  }
  if (children !== undefined) {
    appendChildren(node, children);
  }
  return node;
}

export const h = el;

/**
 * Remove all child nodes of an element.
 * @param {Element} node
 */
export function clear(node) {
  node.replaceChildren();
}

/**
 * @template {Element} T
 * @param {string} selector
 * @param {ParentNode} [root=document]
 * @returns {T | null}
 */
export function qs(selector, root = document) {
  return root.querySelector(selector);
}

/**
 * @template {Element} T
 * @param {string} selector
 * @param {ParentNode} [root=document]
 * @returns {T[]}
 */
export function qsa(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

/**
 * Attach delegated event listener on `root` matching `selector`.
 * Handler signature: `(event, matchedElement) => void`.
 * @param {EventTarget & Partial<Node>} root
 * @param {string} eventType
 * @param {string} selector
 * @param {(event: Event, target: HTMLElement) => void} handler
 * @param {boolean | AddEventListenerOptions} [options]
 * @returns {() => void}
 */
export function delegate(root, eventType, selector, handler, options) {
  /** @param {Event} event */
  const listener = (event) => {
    const rawTarget = event.target;
    const baseEl = rawTarget instanceof Element ? rawTarget : rawTarget instanceof Node ? rawTarget.parentElement : null;
    if (!baseEl) return;
    const matched = baseEl.closest(selector);
    if (!matched) return;
    if (root instanceof Node && !root.contains(matched)) return;
    handler(event, /** @type {HTMLElement} */ (matched));
  };
  root.addEventListener(eventType, listener, options);
  return () => root.removeEventListener(eventType, listener, options);
}

/**
 * Extract positive substring terms from a raw search query (Spec 15.6).
 * @param {string} query
 * @returns {string[]}
 */
export function extractHighlightTerms(query) {
  const raw = String(query ?? '').trim();
  if (!raw) return [];
  const terms = [];
  const tokenRegex = /(-?)(?:(tag|text|title):|#)?(?:"([^"]+)"|(\S+))/gi;
  let match;
  while ((match = tokenRegex.exec(raw)) !== null) {
    const neg = match[1];
    const prefix = (match[2] || '').toLowerCase();
    const isHashTag = match[0].startsWith('#') || match[0].startsWith('-#');
    const content = (match[3] ?? match[4] ?? '').trim();
    if (!content || neg === '-') continue;
    if (content === '|' || content.toUpperCase() === 'OR' || content.toUpperCase() === 'AND') continue;
    if (prefix === 'tag' || isHashTag) {
      terms.push(content.replace(/^#+/, ''));
      continue;
    }
    terms.push(content);
  }
  const unique = Array.from(new Set(terms.filter(Boolean)));
  unique.sort((a, b) => b.length - a.length);
  return unique;
}

/**
 * Build a safe DocumentFragment highlighting substring matches with `<mark class="hl">`.
 * @param {string} text
 * @param {string[]} terms
 * @returns {DocumentFragment}
 */
export function highlightText(text, terms) {
  const frag = document.createDocumentFragment();
  const str = String(text ?? '');
  if (!str || !terms || terms.length === 0) {
    frag.appendChild(document.createTextNode(str));
    return frag;
  }
  const escaped = terms
    .filter(Boolean)
    .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  if (escaped.length === 0) {
    frag.appendChild(document.createTextNode(str));
    return frag;
  }
  const regex = new RegExp(`(${escaped.join('|')})`, 'gi');
  let lastIndex = 0;
  let match;
  while ((match = regex.exec(str)) !== null) {
    if (match.index > lastIndex) {
      frag.appendChild(document.createTextNode(str.slice(lastIndex, match.index)));
    }
    frag.appendChild(el('mark', { class: 'hl', text: match[0] }));
    lastIndex = match.index + match[0].length;
    if (match[0].length === 0) regex.lastIndex += 1;
  }
  if (lastIndex < str.length) {
    frag.appendChild(document.createTextNode(str.slice(lastIndex)));
  }
  return frag;
}

/**
 * Show non-blocking toast notification.
 * @param {string} message
 * @param {'info' | 'success' | 'warning' | 'error'} [type='info']
 * @param {number} [duration=3200]
 */
export function showToast(message, type = 'info', duration = 3200) {
  let container = document.getElementById('ms-toast-root');
  if (!container) {
    container = el('div', { id: 'ms-toast-root', class: 'ms-toast-container', role: 'status', 'aria-live': 'polite' });
    document.body.appendChild(container);
  }
  const toast = el('div', { class: `ms-toast ms-toast--${type}`, text: String(message ?? '') });
  container.appendChild(toast);
  window.setTimeout(() => {
    toast.remove();
  }, duration);
}

/**
 * Show modal confirmation dialog using DOM nodes (no window.confirm).
 * @param {{
 *   title?: string,
 *   message?: string,
 *   confirmText?: string,
 *   cancelText?: string,
 *   danger?: boolean,
 * }} [options]
 * @returns {Promise<boolean>}
 */
export function confirmDialog(options = {}) {
  const {
    title = '确认操作',
    message = '',
    confirmText = '确认',
    cancelText = '取消',
    danger = false,
  } = options;

  return new Promise((resolve) => {
    const cancelBtn = el('button', { type: 'button', class: 'ms-btn', text: cancelText });
    const okBtn = el('button', {
      type: 'button',
      class: danger ? 'ms-btn ms-btn--danger' : 'ms-btn ms-btn--primary',
      text: confirmText,
    });

    const dialog = el('div', { class: 'ms-dialog', role: 'dialog', 'aria-modal': 'true' }, [
      el('h3', { class: 'ms-dialog__title', text: title }),
      el('p', { class: 'ms-dialog__body', text: message }),
      el('div', { class: 'ms-dialog__actions' }, [cancelBtn, okBtn]),
    ]);
    const backdrop = el('div', { class: 'ms-dialog-backdrop' }, [dialog]);

    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKeyDown);
      backdrop.remove();
      resolve(result);
    };

    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        finish(false);
      }
    };

    cancelBtn.addEventListener('click', () => finish(false));
    okBtn.addEventListener('click', () => finish(true));
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) finish(false);
    });
    document.addEventListener('keydown', onKeyDown);

    document.body.appendChild(backdrop);
    okBtn.focus();
  });
}

/**
 * Get stored theme preference ('system' | 'dark' | 'light').
 * @returns {'system' | 'dark' | 'light'}
 */
export function getTheme() {
  try {
    const saved = localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === 'dark' || saved === 'light' || saved === 'system') return saved;
  } catch {
    // ignore storage errors
  }
  return 'system';
}

/**
 * Get effective resolved theme ('dark' | 'light').
 * @returns {'dark' | 'light'}
 */
export function getResolvedTheme() {
  const pref = getTheme();
  if (pref === 'dark' || pref === 'light') return pref;
  return window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
}

/**
 * Apply theme to `<html data-theme="...">` and persist preference.
 * @param {'system' | 'dark' | 'light'} mode
 */
export function setTheme(mode) {
  const root = document.documentElement;
  if (mode === 'dark' || mode === 'light') {
    root.setAttribute('data-theme', mode);
  } else {
    root.removeAttribute('data-theme');
  }
  try {
    localStorage.setItem(THEME_STORAGE_KEY, mode);
  } catch {
    // ignore storage errors
  }
}

/**
 * Initialize theme from localStorage on page load.
 * @returns {'system' | 'dark' | 'light'}
 */
export function initTheme() {
  const pref = getTheme();
  setTheme(pref);
  return pref;
}

/**
 * Toggle between dark and light themes and return the new resolved theme.
 * @returns {'dark' | 'light'}
 */
export function toggleTheme() {
  const next = getResolvedTheme() === 'dark' ? 'light' : 'dark';
  setTheme(next);
  return next;
}

/**
 * Debounce function execution.
 * @template {(...args: any[]) => void} F
 * @param {F} fn
 * @param {number} [wait=250]
 * @returns {F}
 */
export function debounce(fn, wait = 250) {
  /** @type {number | undefined} */
  let timer;
  return /** @type {F} */ (function debounced(...args) {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => fn.apply(this, args), wait);
  });
}

const SVG_NS = 'http://www.w3.org/2000/svg';

/**
 * Helper to create an SVG child element with attributes.
 * @param {string} tag
 * @param {Record<string, string>} attrs
 * @returns {SVGElement}
 */
function svgNode(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    node.setAttribute(k, v);
  }
  return node;
}

/**
 * Create a clean linear SVG icon using DOM namespaces (pure DOM nodes, zero Emoji).
 * @param {string} name
 * @param {number} [size=16]
 * @returns {SVGSVGElement}
 */
export function createSvgIcon(name, size = 16) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');

  switch (name) {
    case 'copy':
      svg.append(
        svgNode('rect', { x: '9', y: '9', width: '13', height: '13', rx: '2', ry: '2' }),
        svgNode('path', { d: 'M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1' })
      );
      break;
    case 'download':
      svg.append(
        svgNode('path', { d: 'M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4' }),
        svgNode('polyline', { points: '7 10 12 15 17 10' }),
        svgNode('line', { x1: '12', y1: '15', x2: '12', y2: '3' })
      );
      break;
    case 'link':
      svg.append(
        svgNode('path', { d: 'M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71' }),
        svgNode('path', { d: 'M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71' })
      );
      break;
    case 'share':
      svg.append(
        svgNode('circle', { cx: '18', cy: '5', r: '3' }),
        svgNode('circle', { cx: '6', cy: '12', r: '3' }),
        svgNode('circle', { cx: '18', cy: '19', r: '3' }),
        svgNode('line', { x1: '8.59', y1: '13.51', x2: '15.42', y2: '17.49' }),
        svgNode('line', { x1: '15.41', y1: '6.51', x2: '8.59', y2: '10.49' })
      );
      break;
    case 'external':
      svg.append(
        svgNode('path', { d: 'M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6' }),
        svgNode('polyline', { points: '15 3 21 3 21 9' }),
        svgNode('line', { x1: '10', y1: '14', x2: '21', y2: '3' })
      );
      break;
    case 'text':
      svg.append(
        svgNode('path', { d: 'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z' }),
        svgNode('polyline', { points: '14 2 14 8 20 8' }),
        svgNode('line', { x1: '8', y1: '13', x2: '16', y2: '13' }),
        svgNode('line', { x1: '8', y1: '17', x2: '13', y2: '17' })
      );
      break;
    case 'similar':
      svg.append(
        svgNode('rect', { x: '3', y: '3', width: '11', height: '11', rx: '2' }),
        svgNode('rect', { x: '10', y: '10', width: '11', height: '11', rx: '2' })
      );
      break;
    case 'stitch-copy':
      svg.append(
        svgNode('rect', { x: '5', y: '2', width: '14', height: '8', rx: '1.5' }),
        svgNode('rect', { x: '5', y: '14', width: '14', height: '8', rx: '1.5' }),
        svgNode('line', { x1: '12', y1: '10', x2: '12', y2: '14' })
      );
      break;
    case 'stitch-download':
      svg.append(
        svgNode('rect', { x: '4', y: '2', width: '16', height: '6', rx: '1.5' }),
        svgNode('rect', { x: '4', y: '10', width: '16', height: '6', rx: '1.5' }),
        svgNode('polyline', { points: '9 19 12 22 15 19' }),
        svgNode('line', { x1: '12', y1: '16', x2: '12', y2: '22' })
      );
      break;
    case 'gallery':
      svg.append(
        svgNode('rect', { x: '3', y: '3', width: '7', height: '7', rx: '1.5' }),
        svgNode('rect', { x: '14', y: '3', width: '7', height: '7', rx: '1.5' }),
        svgNode('rect', { x: '3', y: '14', width: '7', height: '7', rx: '1.5' }),
        svgNode('rect', { x: '14', y: '14', width: '7', height: '7', rx: '1.5' })
      );
      break;
    case 'layers':
      svg.append(
        svgNode('polygon', { points: '12 2 2 7 12 12 22 7 12 2' }),
        svgNode('polyline', { points: '2 12 12 17 22 12' }),
        svgNode('polyline', { points: '2 17 12 22 22 17' })
      );
      break;
    case 'scroll-tall':
      svg.append(
        svgNode('rect', { x: '6', y: '2', width: '12', height: '20', rx: '2' }),
        svgNode('line', { x1: '9', y1: '7', x2: '15', y2: '7' }),
        svgNode('line', { x1: '9', y1: '12', x2: '15', y2: '12' }),
        svgNode('line', { x1: '9', y1: '17', x2: '13', y2: '17' })
      );
      break;
    case 'star':
      svg.append(
        svgNode('polygon', {
          points: '12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2',
        })
      );
      break;
    case 'star-filled':
      svg.append(
        svgNode('polygon', {
          points: '12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2',
          fill: 'currentColor',
        })
      );
      break;
    case 'sun':
      svg.append(svgNode('circle', { cx: '12', cy: '12', r: '4' }));
      for (const [x1, y1, x2, y2] of [
        ['12', '2', '12', '4'],
        ['12', '20', '12', '22'],
        ['4.93', '4.93', '6.34', '6.34'],
        ['17.66', '17.66', '19.07', '19.07'],
        ['2', '12', '4', '12'],
        ['20', '12', '22', '12'],
        ['6.34', '17.66', '4.93', '19.07'],
        ['19.07', '4.93', '17.66', '6.34'],
      ]) {
        svg.append(svgNode('line', { x1, y1, x2, y2 }));
      }
      break;
    case 'moon':
      svg.append(svgNode('path', { d: 'M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z' }));
      break;
    case 'close':
      svg.append(
        svgNode('line', { x1: '18', y1: '6', x2: '6', y2: '18' }),
        svgNode('line', { x1: '6', y1: '6', x2: '18', y2: '18' })
      );
      break;
    default:
      break;
  }

  return svg;
}
