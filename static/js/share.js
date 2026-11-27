/**
 * Share page (`/m/{id}`) client renderer (Spec 20 & CONVENTIONS section 4).
 * Reads server-injected JSON from `#meme-data`, applies Spoiler/NSFW blur gate,
 * renders full image list + metadata + copy/download/stitch actions + lightbox.
 */

import {
  el,
  clear,
  qs,
  delegate,
  showToast,
  initTheme,
  getResolvedTheme,
  toggleTheme,
} from './shared/dom.js';
import { formatLocalTime, formatRelativeTime } from './shared/format.js';
import { copyAssetImage, copyText, downloadUrl, stitchAndOutput } from './shared/clipboard.js';
import { openLightbox } from './shared/lightbox.js';

const SENSITIVE_PREF_KEY = 'ms_show_sensitive';

function readDirectSensitivePref() {
  try {
    return localStorage.getItem(SENSITIVE_PREF_KEY) === '1';
  } catch {
    return false;
  }
}

function syncThemeButton(btn) {
  if (!btn) return;
  btn.textContent = getResolvedTheme() === 'dark' ? '浅色主题' : '深色主题';
}

function parseMemeData() {
  const scriptEl = document.getElementById('meme-data');
  if (!scriptEl) return null;
  const raw = (scriptEl.textContent || '').trim();
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

function initSharePage() {
  initTheme();
  const themeBtn = qs('#shareThemeBtn');
  syncThemeButton(themeBtn);
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      toggleTheme();
      syncThemeButton(themeBtn);
    });
  }

  const root = qs('#shareRoot');
  if (!root) return;

  const meme = parseMemeData();
  if (!meme || typeof meme !== 'object') {
    clear(root);
    root.appendChild(
      el('div', { class: 'empty-box' }, [
        el('h2', { class: 'empty-box__title', text: '无法加载该梗图' }),
        el('p', { class: 'empty-box__desc', text: '分享数据缺失或已被移除。' }),
        el('a', { href: '/', class: 'ms-btn ms-btn--primary', text: '打开图库' }),
      ])
    );
    return;
  }

  const assets = Array.isArray(meme.assets) ? meme.assets : [];
  const isSensitive = Boolean(meme.is_spoiler || meme.is_nsfw);
  let revealed = !isSensitive || readDirectSensitivePref();

  const sensitiveLabel = meme.is_nsfw && meme.is_spoiler ? 'NSFW · 剧透' : meme.is_nsfw ? 'NSFW 敏感内容' : '剧透内容';

  const gallery = el('div', { class: 'share-gallery' });

  function updateBlurState() {
    const imgs = gallery.querySelectorAll('.share-asset-card__img');
    const gates = gallery.querySelectorAll('.sensitive-overlay');
    imgs.forEach((img) => img.classList.toggle('is-blurred', !revealed));
    gates.forEach((gate) => {
      /** @type {HTMLElement} */ (gate).hidden = revealed;
    });
  }

  assets.forEach((asset, idx) => {
    const img = el('img', {
      class: revealed ? 'share-asset-card__img' : 'share-asset-card__img is-blurred',
      src: asset.url,
      alt: assets.length > 1 ? `${meme.title || '梗图'} (${idx + 1}/${assets.length})` : meme.title || '梗图',
      loading: idx === 0 ? 'eager' : 'lazy',
    });

    const gate = el(
      'button',
      {
        type: 'button',
        class: 'sensitive-overlay',
        dataset: { action: 'reveal' },
        hidden: revealed,
      },
      [
        el('span', { class: 'sensitive-overlay__pill', text: sensitiveLabel }),
        el('span', { class: 'sensitive-overlay__hint', text: '点击显示图片内容' }),
      ]
    );

    const imgWrap = el(
      'div',
      { class: 'share-asset-card__img-wrap', dataset: { action: 'lightbox', idx: String(idx) } },
      [img, gate]
    );

    const metaLabel = [
      assets.length > 1 ? `第 ${idx + 1} / ${assets.length} 张` : '单图',
      asset.width && asset.height ? `${asset.width} × ${asset.height}` : '',
      asset.is_animated ? '动图' : '',
    ]
      .filter(Boolean)
      .join(' · ');

    const bar = el('div', { class: 'share-asset-card__bar' }, [
      el('span', { text: metaLabel }),
      el('div', { style: { display: 'flex', gap: '6px' } }, [
        el('button', {
          type: 'button',
          class: 'ms-btn',
          dataset: { action: 'copy-asset', idx: String(idx) },
          text: '复制图片',
        }),
        el('button', {
          type: 'button',
          class: 'ms-btn',
          dataset: { action: 'download-asset', idx: String(idx) },
          text: '下载原图',
        }),
      ]),
    ]);

    gallery.appendChild(el('article', { class: 'share-asset-card' }, [imgWrap, bar]));
  });

  // Info sidebar
  const infoChildren = [];
  const badges = [];
  if (meme.is_nsfw) badges.push(el('span', { class: 'meme-badge', text: 'NSFW' }));
  if (meme.is_spoiler) badges.push(el('span', { class: 'meme-badge', text: '剧透' }));
  if (assets.length > 1) badges.push(el('span', { class: 'meme-badge', text: `📚 ${assets.length} 张` }));
  if (meme.is_animated) badges.push(el('span', { class: 'meme-badge meme-badge--gif', text: 'GIF' }));
  if (meme.is_long) badges.push(el('span', { class: 'meme-badge', text: '📜 长图' }));

  if (badges.length > 0) {
    infoChildren.push(el('div', { style: { display: 'flex', gap: '6px', flexWrap: 'wrap' } }, badges));
  }

  infoChildren.push(el('h1', { class: 'share-title', text: meme.title || `梗图 #${meme.id}` }));

  const metaParts = [];
  if (meme.posted_at) {
    metaParts.push(`${formatLocalTime(meme.posted_at)}（${formatRelativeTime(meme.posted_at)}）`);
  }
  if (meme.source && meme.source.name) {
    metaParts.push(`来源：${meme.source.name}`);
  }
  if (metaParts.length > 0) {
    infoChildren.push(el('div', { style: { fontSize: '0.84rem', color: 'var(--text-muted)' }, text: metaParts.join(' · ') }));
  }

  if (meme.text_content) {
    infoChildren.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: '图中文字' }),
        el('div', { class: 'ms-lightbox__ocr', text: meme.text_content }),
      ])
    );
  }

  if (meme.description) {
    infoChildren.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: '画面与梗点描述' }),
        el('div', { class: 'ms-lightbox__desc', text: meme.description }),
      ])
    );
  }

  if (Array.isArray(meme.tags) && meme.tags.length > 0) {
    const tagsWrap = el('div', { class: 'ms-lightbox__tags' });
    for (const tag of meme.tags) {
      tagsWrap.appendChild(
        el('a', {
          class: 'ms-lightbox__tag',
          href: `/?q=${encodeURIComponent(`#${tag}`)}`,
          text: `#${tag}`,
        })
      );
    }
    infoChildren.push(
      el('div', {}, [
        el('div', { class: 'ms-lightbox__section-label', text: '标签（点击在图库搜索）' }),
        tagsWrap,
      ])
    );
  }

  const sourceHref = meme.discord_url || meme.original_url;
  if (sourceHref) {
    infoChildren.push(
      el('div', { style: { fontSize: '0.85rem' } }, [
        el('a', {
          href: sourceHref,
          target: '_blank',
          rel: 'noopener noreferrer',
          text: meme.discord_url ? '查看 Discord 原帖消息 ↗' : '查看原始图片链接 ↗',
        }),
      ])
    );
  }

  const actions = [
    el('button', {
      type: 'button',
      class: 'ms-btn ms-btn--primary',
      dataset: { action: 'copy-cover' },
      text: assets.length > 1 ? '复制首图' : '复制图片',
    }),
    el('button', {
      type: 'button',
      class: 'ms-btn',
      dataset: { action: 'download-cover' },
      text: assets.length > 1 ? '下载首图' : '下载原图',
    }),
    el('button', {
      type: 'button',
      class: 'ms-btn',
      dataset: { action: 'copy-share-url' },
      text: '复制本页链接',
    }),
    el('a', {
      href: '/',
      class: 'ms-btn',
      text: '打开图库',
    }),
  ];

  if (meme.text_content) {
    actions.push(
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { action: 'copy-ocr' },
        text: '复制图中文字',
      })
    );
  }

  if (assets.length > 1) {
    actions.push(
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { action: 'stitch-copy' },
        text: '拼成长图复制',
      }),
      el('button', {
        type: 'button',
        class: 'ms-btn',
        dataset: { action: 'stitch-download' },
        text: '拼成长图下载',
      })
    );
  }

  infoChildren.push(el('div', { class: 'share-actions' }, actions));

  const infoPanel = el('aside', { class: 'share-info-panel' }, infoChildren);
  const layout = el('div', { class: 'share-layout' }, [gallery, infoPanel]);

  clear(root);
  root.appendChild(layout);

  // Delegated interactions
  delegate(root, 'click', '[data-action]', async (event, target) => {
    const action = target.dataset.action;
    if (action === 'reveal') {
      event.stopPropagation();
      revealed = true;
      updateBlurState();
      return;
    }
    if (action === 'lightbox') {
      if (!revealed) {
        revealed = true;
        updateBlurState();
        return;
      }
      const idx = Number(target.dataset.idx || '0');
      openLightbox(meme, {
        initialIndex: idx,
        revealed: true,
        onTagClick: (tag) => {
          window.location.href = `/?q=${encodeURIComponent(`#${tag}`)}`;
        },
      });
      return;
    }
    if (action === 'copy-asset') {
      const idx = Number(target.dataset.idx || '0');
      if (assets[idx]) {
        try {
          await copyAssetImage(assets[idx]);
        } catch (err) {
          showToast(err instanceof Error ? err.message : '复制失败', 'error');
        }
      }
      return;
    }
    if (action === 'download-asset') {
      const idx = Number(target.dataset.idx || '0');
      if (assets[idx]) downloadUrl(assets[idx].url);
      return;
    }
    if (action === 'copy-cover' && assets[0]) {
      try {
        await copyAssetImage(assets[0]);
      } catch (err) {
        showToast(err instanceof Error ? err.message : '复制失败', 'error');
      }
      return;
    }
    if (action === 'download-cover' && assets[0]) {
      downloadUrl(assets[0].url);
      return;
    }
    if (action === 'copy-share-url') {
      const ok = await copyText(window.location.href);
      showToast(ok ? '分享链接已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }
    if (action === 'copy-ocr' && meme.text_content) {
      const ok = await copyText(meme.text_content);
      showToast(ok ? '图中文字已复制' : '复制失败', ok ? 'success' : 'error');
      return;
    }
    if (action === 'stitch-copy') {
      try {
        await stitchAndOutput(assets, { mode: 'copy', filename: `meme-${meme.id}-long.png` });
      } catch (err) {
        showToast(err instanceof Error ? err.message : '拼接失败', 'error');
      }
      return;
    }
    if (action === 'stitch-download') {
      try {
        await stitchAndOutput(assets, { mode: 'download', filename: `meme-${meme.id}-long.png` });
      } catch (err) {
        showToast(err instanceof Error ? err.message : '拼接失败', 'error');
      }
    }
  });
}

initSharePage();
