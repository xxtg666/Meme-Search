/**
 * Shared Lightbox viewer (Round 4):
 * - Top pure linear SVG icon action toolbar placed directly ABOVE title (desktop & mobile)
 * - Zero Emoji, zero original external links, zero source channel name
 * - Multi-image prev/next (buttons, ArrowLeft/ArrowRight, swipe), wheel/pinch zoom, pan drag, spoiler/NSFW gate
 */

import { el, clear, highlightText, showToast, createSvgIcon } from './dom.js';
import { formatLocalTime, formatRelativeTime } from './format.js';
import { copyAssetImage, copyText, downloadUrl, stitchAndOutput } from './clipboard.js';

let activeCleanup = null;

/**
 * Close active lightbox if open.
 */
export function closeLightbox() {
  if (activeCleanup) {
    const fn = activeCleanup;
    activeCleanup = null;
    fn();
  }
}

/**
 * Build a pure linear SVG icon action button for the lightbox/share top toolbar.
 * @param {string} iconName
 * @param {string} label
 * @param {{ primary?: boolean, href?: string }} [opts]
 */
function buildIconAction(iconName, label, opts = {}) {
  const cls = opts.primary
    ? 'ms-lightbox__action-btn ms-lightbox__action-btn--primary'
    : 'ms-lightbox__action-btn';
  if (opts.href) {
    return el(
      'a',
      {
        class: cls,
        href: opts.href,
        target: '_blank',
        rel: 'noopener',
        title: label,
        'aria-label': label,
      },
      [createSvgIcon(iconName, 17)]
    );
  }
  return el(
    'button',
    {
      type: 'button',
      class: cls,
      title: label,
      'aria-label': label,
    },
    [createSvgIcon(iconName, 17)]
  );
}

/**
 * Open lightbox for a MemeOut (or AdminMemeOut) item.
 * @param {Record<string, any>} meme
 * @param {{
 *   initialIndex?: number,
 *   revealed?: boolean,
 *   allowDirectSensitive?: boolean,
 *   highlightTerms?: string[],
 *   onTagClick?: (tag: string) => void,
 *   onFindSimilar?: (meme: Record<string, any>) => void,
 *   onReveal?: (memeId: number) => void,
 * }} [options]
 */
export function openLightbox(meme, options = {}) {
  closeLightbox();

  const assets = Array.isArray(meme.assets) && meme.assets.length > 0 ? meme.assets : [];
  if (assets.length === 0) return;

  const highlightTerms = options.highlightTerms || [];
  let index = Math.min(Math.max(0, options.initialIndex || 0), assets.length - 1);
  const isSensitive = Boolean(meme.is_spoiler || meme.is_nsfw);
  let isRevealed = !isSensitive || Boolean(options.revealed) || Boolean(options.allowDirectSensitive);

  let scale = 1;
  let tx = 0;
  let ty = 0;

  const counterEl = el('div', { class: 'ms-lightbox__counter' });
  const zoomOutBtn = el('button', { type: 'button', class: 'ms-lightbox__icon-btn', title: '缩小', text: '−' });
  const zoomResetBtn = el('button', { type: 'button', class: 'ms-lightbox__icon-btn', title: '重置缩放', text: '1:1' });
  const zoomInBtn = el('button', { type: 'button', class: 'ms-lightbox__icon-btn', title: '放大', text: '+' });
  const closeBtn = el(
    'button',
    { type: 'button', class: 'ms-lightbox__icon-btn', title: '关闭 (Esc)', 'aria-label': '关闭' },
    [createSvgIcon('close', 16)]
  );

  const topbar = el('div', { class: 'ms-lightbox__topbar' }, [
    counterEl,
    el('div', { class: 'ms-lightbox__controls' }, [zoomOutBtn, zoomResetBtn, zoomInBtn, closeBtn]),
  ]);

  const imgEl = el('img', { class: 'ms-lightbox__img', alt: meme.title || '吊图' });
  const sensitiveLabel = meme.is_nsfw && meme.is_spoiler ? 'NSFW · 剧透' : meme.is_nsfw ? 'NSFW 敏感内容' : '剧透内容';
  const gateBtn = el('button', { type: 'button', class: 'ms-lightbox__sensitive-gate' }, [
    el('strong', { text: sensitiveLabel }),
    el('span', { style: { fontSize: '0.82rem', opacity: '0.82' }, text: '点击解除模糊查看原图' }),
  ]);

  const viewport = el('div', { class: 'ms-lightbox__viewport' }, [imgEl, gateBtn]);

  const prevBtn = el('button', {
    type: 'button',
    class: 'ms-lightbox__nav ms-lightbox__nav--prev',
    title: '上一张 (←)',
    'aria-label': '上一张',
    text: '‹',
  });
  const nextBtn = el('button', {
    type: 'button',
    class: 'ms-lightbox__nav ms-lightbox__nav--next',
    title: '下一张 (→)',
    'aria-label': '下一张',
    text: '›',
  });

  const thumbsBar = el('div', { class: 'ms-lightbox__thumbs', hidden: assets.length <= 1 });
  const stageChildren = [topbar, viewport];
  if (assets.length > 1) {
    stageChildren.push(prevBtn, nextBtn, thumbsBar);
  }
  const stageWrap = el('div', { class: 'ms-lightbox__stage-wrap' }, stageChildren);

  // Top Pure Linear SVG Icon Toolbar (Placed ABOVE Title on Desktop & Mobile)
  const sharePath = meme.share_url || `/m/${meme.id}`;
  const copyImgBtn = buildIconAction('copy', '复制当前图', { primary: true });
  const downloadBtn = buildIconAction('download', '下载原图');
  const copyLinkBtn = buildIconAction('link', '复制图片链接');
  const copyShareBtn = buildIconAction('share', '复制分享链接');
  const openShareLink = buildIconAction('external', '打开独立分享页', { href: sharePath });

  const toolbarButtons = [copyImgBtn, downloadBtn, copyLinkBtn, copyShareBtn, openShareLink];

  if (meme.text_content) {
    const copyOcrBtn = buildIconAction('text', '复制图中文字');
    copyOcrBtn.addEventListener('click', async () => {
      const ok = await copyText(meme.text_content);
      showToast(ok ? '图中文字已复制' : '复制失败', ok ? 'success' : 'error');
    });
    toolbarButtons.push(copyOcrBtn);
  }

  if (options.onFindSimilar) {
    const simBtn = buildIconAction('similar', '找相似');
    simBtn.addEventListener('click', () => {
      closeLightbox();
      options.onFindSimilar(meme);
    });
    toolbarButtons.push(simBtn);
  }

  if (assets.length > 1) {
    const stitchCopyBtn = buildIconAction('stitch-copy', '拼成长图并复制');
    const stitchDlBtn = buildIconAction('stitch-download', '拼成长图并下载');
    stitchCopyBtn.addEventListener('click', async () => {
      stitchCopyBtn.disabled = true;
      try {
        await stitchAndOutput(assets, { mode: 'copy', filename: `meme-${meme.id}-long.png` });
      } catch (err) {
        showToast(err instanceof Error ? err.message : '拼接长图失败', 'error');
      } finally {
        stitchCopyBtn.disabled = false;
      }
    });
    stitchDlBtn.addEventListener('click', async () => {
      stitchDlBtn.disabled = true;
      try {
        await stitchAndOutput(assets, { mode: 'download', filename: `meme-${meme.id}-long.png` });
      } catch (err) {
        showToast(err instanceof Error ? err.message : '拼接长图失败', 'error');
      } finally {
        stitchDlBtn.disabled = false;
      }
    });
    toolbarButtons.push(stitchCopyBtn, stitchDlBtn);
  }

  const iconToolbar = el('div', { class: 'ms-icon-toolbar', role: 'toolbar', 'aria-label': '图片操作' }, toolbarButtons);

  // Sidebar Content: Icon Toolbar -> Title -> Meta -> OCR -> Description -> Tags
  const titleEl = el('h2', { class: 'ms-lightbox__title' }, [
    highlightText(meme.title || `#${meme.id}`, highlightTerms),
  ]);

  const metaItems = [];
  if (meme.posted_at) {
    metaItems.push(
      el('span', {
        title: formatLocalTime(meme.posted_at, { seconds: true }),
        text: `${formatLocalTime(meme.posted_at)}（${formatRelativeTime(meme.posted_at)}）`,
      })
    );
  }
  const dimSpan = el('span');
  metaItems.push(dimSpan);
  const metaRow = el('div', { class: 'ms-lightbox__meta' }, metaItems);

  const sidebarParts = [iconToolbar, titleEl, metaRow];

  if (meme.text_content) {
    sidebarParts.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: '图中文字' }),
        el('div', { class: 'ms-lightbox__ocr' }, [highlightText(meme.text_content, highlightTerms)]),
      ])
    );
  }

  if (meme.description) {
    sidebarParts.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: '描述' }),
        el('div', { class: 'ms-lightbox__desc' }, [highlightText(meme.description, highlightTerms)]),
      ])
    );
  }

  if (Array.isArray(meme.tags) && meme.tags.length > 0) {
    const tagList = el('div', { class: 'ms-lightbox__tags' });
    for (const tag of meme.tags) {
      const btn = el('button', {
        type: 'button',
        class: 'ms-lightbox__tag',
        dataset: { tag },
        text: `#${tag}`,
      });
      tagList.appendChild(btn);
    }
    tagList.addEventListener('click', (e) => {
      const target = e.target instanceof Element ? e.target.closest('[data-tag]') : null;
      if (!target) return;
      const t = target.getAttribute('data-tag') || '';
      if (t && options.onTagClick) {
        closeLightbox();
        options.onTagClick(t);
      }
    });
    sidebarParts.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: `标签（共 ${meme.tags.length} 个）` }),
        tagList,
      ])
    );
  }

  const sidebar = el('aside', { class: 'ms-lightbox__sidebar' }, sidebarParts);
  const root = el('div', { class: 'ms-lightbox', role: 'dialog', 'aria-modal': 'true' }, [stageWrap, sidebar]);

  function applyTransform() {
    imgEl.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
    zoomResetBtn.textContent = `${Math.round(scale * 100)}%`;
  }

  function resetZoom() {
    scale = 1;
    tx = 0;
    ty = 0;
    applyTransform();
  }

  function clampScale(next) {
    return Math.min(6, Math.max(0.5, next));
  }

  function renderThumbnails() {
    if (assets.length <= 1) return;
    clear(thumbsBar);
    assets.forEach((asset, idx) => {
      const thumbBtn = el(
        'button',
        {
          type: 'button',
          class: idx === index ? 'ms-lightbox__thumb is-active' : 'ms-lightbox__thumb',
          dataset: { idx: String(idx) },
        },
        [el('img', { src: asset.thumb_url || asset.url, alt: `第 ${idx + 1} 张` })]
      );
      thumbsBar.appendChild(thumbBtn);
    });
  }

  function syncSensitiveState() {
    if (isRevealed) {
      imgEl.classList.remove('is-blurred');
      gateBtn.hidden = true;
    } else {
      imgEl.classList.add('is-blurred');
      gateBtn.hidden = false;
    }
  }

  function renderCurrent() {
    const cur = assets[index];
    resetZoom();
    imgEl.src = cur.url;
    counterEl.textContent = assets.length > 1 ? `${index + 1} / ${assets.length}` : cur.is_animated ? '动图' : '原图';
    dimSpan.textContent = cur.width && cur.height ? `${cur.width} × ${cur.height}` : '';
    syncSensitiveState();
    if (assets.length > 1) {
      const thumbNodes = thumbsBar.querySelectorAll('.ms-lightbox__thumb');
      thumbNodes.forEach((node, idx) => node.classList.toggle('is-active', idx === index));
    }
  }

  function goDelta(delta) {
    if (assets.length <= 1) return;
    index = (index + delta + assets.length) % assets.length;
    renderCurrent();
  }

  renderThumbnails();
  renderCurrent();

  gateBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    isRevealed = true;
    syncSensitiveState();
    if (options.onReveal && meme.id) options.onReveal(meme.id);
  });

  copyImgBtn.addEventListener('click', async () => {
    copyImgBtn.disabled = true;
    try {
      await copyAssetImage(assets[index]);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '复制图片失败', 'error');
    } finally {
      copyImgBtn.disabled = false;
    }
  });

  downloadBtn.addEventListener('click', () => {
    downloadUrl(assets[index].url);
  });

  copyLinkBtn.addEventListener('click', async () => {
    const abs = new URL(assets[index].url, window.location.origin).href;
    const ok = await copyText(abs);
    showToast(ok ? '图片链接已复制' : '复制失败', ok ? 'success' : 'error');
  });

  copyShareBtn.addEventListener('click', async () => {
    const abs = new URL(sharePath, window.location.origin).href;
    const ok = await copyText(abs);
    showToast(ok ? '分享页链接已复制' : '复制失败', ok ? 'success' : 'error');
  });

  zoomInBtn.addEventListener('click', () => {
    scale = clampScale(scale * 1.25);
    applyTransform();
  });
  zoomOutBtn.addEventListener('click', () => {
    scale = clampScale(scale / 1.25);
    if (scale <= 1) {
      tx = 0;
      ty = 0;
    }
    applyTransform();
  });
  zoomResetBtn.addEventListener('click', resetZoom);
  closeBtn.addEventListener('click', closeLightbox);
  prevBtn.addEventListener('click', () => goDelta(-1));
  nextBtn.addEventListener('click', () => goDelta(1));

  thumbsBar.addEventListener('click', (e) => {
    const btn = e.target instanceof Element ? e.target.closest('[data-idx]') : null;
    if (!btn) return;
    const nextIdx = Number(btn.getAttribute('data-idx'));
    if (Number.isFinite(nextIdx) && nextIdx !== index) {
      index = nextIdx;
      renderCurrent();
    }
  });

  // Wheel zoom
  viewport.addEventListener(
    'wheel',
    (e) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
      scale = clampScale(scale * factor);
      if (scale <= 1.02 && scale >= 0.98) {
        scale = 1;
        tx = 0;
        ty = 0;
      }
      applyTransform();
    },
    { passive: false }
  );

  // Double-click zoom toggle
  viewport.addEventListener('dblclick', (e) => {
    if (e.target === gateBtn || gateBtn.contains(/** @type {Node} */ (e.target))) return;
    if (scale > 1.05) {
      resetZoom();
    } else {
      scale = 2.2;
      applyTransform();
    }
  });

  // Pointer pan + pinch-to-zoom + swipe
  /** @type {Map<number, { x: number, y: number }>} */
  const pointers = new Map();
  let startPinchDist = 0;
  let startPinchScale = 1;
  let dragMoved = false;
  let swipeStartX = 0;
  let swipeStartY = 0;

  viewport.addEventListener('pointerdown', (e) => {
    if (e.target === gateBtn || gateBtn.contains(/** @type {Node} */ (e.target))) return;
    viewport.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers.size === 1) {
      dragMoved = false;
      swipeStartX = e.clientX;
      swipeStartY = e.clientY;
      if (scale > 1) viewport.classList.add('is-dragging');
    } else if (pointers.size === 2) {
      const pts = Array.from(pointers.values());
      startPinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      startPinchScale = scale;
    }
  });

  viewport.addEventListener('pointermove', (e) => {
    const prev = pointers.get(e.pointerId);
    if (!prev) return;
    const dx = e.clientX - prev.x;
    const dy = e.clientY - prev.y;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (pointers.size === 2 && startPinchDist > 0) {
      const pts = Array.from(pointers.values());
      const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      scale = clampScale(startPinchScale * (dist / startPinchDist));
      dragMoved = true;
      applyTransform();
    } else if (pointers.size === 1 && scale > 1) {
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) dragMoved = true;
      tx += dx;
      ty += dy;
      applyTransform();
    } else if (pointers.size === 1) {
      if (Math.abs(e.clientX - swipeStartX) > 10 || Math.abs(e.clientY - swipeStartY) > 10) {
        dragMoved = true;
      }
    }
  });

  const finishPointer = (e) => {
    if (!pointers.has(e.pointerId)) return;
    pointers.delete(e.pointerId);
    viewport.classList.remove('is-dragging');

    if (pointers.size === 0) {
      const totalDx = e.clientX - swipeStartX;
      const totalDy = e.clientY - swipeStartY;
      if (scale <= 1.02 && assets.length > 1 && Math.abs(totalDx) > 55 && Math.abs(totalDx) > Math.abs(totalDy) * 1.4) {
        goDelta(totalDx < 0 ? 1 : -1);
        return;
      }
      if (!dragMoved && e.target === viewport) {
        closeLightbox();
      }
    }
  };

  viewport.addEventListener('pointerup', finishPointer);
  viewport.addEventListener('pointercancel', finishPointer);

  const onKeyDown = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeLightbox();
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      goDelta(-1);
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      goDelta(1);
    }
  };

  const prevOverflow = document.body.style.overflow;
  document.body.style.overflow = 'hidden';
  document.addEventListener('keydown', onKeyDown);
  document.body.appendChild(root);

  activeCleanup = () => {
    document.removeEventListener('keydown', onKeyDown);
    document.body.style.overflow = prevOverflow;
    root.remove();
  };
}
