/**
 * Shared clipboard, download, long-image stitching, and image resize utilities (Spec 19.8, 19.9).
 */

import { showToast } from './dom.js';

const MAX_STITCH_SIDE = 16384;
const MAX_STITCH_PIXELS = 16_000_000;

/**
 * Check whether current context supports writing image Blobs to clipboard.
 * @returns {boolean}
 */
export function canWriteImageClipboard() {
  return Boolean(
    window.isSecureContext &&
      navigator.clipboard &&
      typeof navigator.clipboard.write === 'function' &&
      typeof window.ClipboardItem !== 'undefined'
  );
}

/**
 * Copy plain text to clipboard with fallback for non-HTTPS LAN contexts.
 * @param {string} text
 * @returns {Promise<boolean>}
 */
export async function copyText(text) {
  const str = String(text ?? '');
  if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(str);
      return true;
    } catch {
      // fall through to textarea fallback
    }
  }
  const ta = document.createElement('textarea');
  ta.value = str;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.top = '-9999px';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch {
    ok = false;
  } finally {
    ta.remove();
  }
  return ok;
}

/**
 * Trigger browser download for a URL.
 * @param {string} url
 * @param {string} [filename]
 */
export function downloadUrl(url, filename) {
  const a = document.createElement('a');
  a.href = url;
  if (filename) {
    a.download = filename;
  } else {
    const clean = url.split('?')[0];
    a.download = clean.substring(clean.lastIndexOf('/') + 1) || 'meme';
  }
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/**
 * Trigger browser download for a Blob.
 * @param {Blob} blob
 * @param {string} filename
 */
export function downloadBlob(blob, filename) {
  const objUrl = URL.createObjectURL(blob);
  downloadUrl(objUrl, filename);
  window.setTimeout(() => URL.revokeObjectURL(objUrl), 10_000);
}

/**
 * Load an image from URL or Object URL.
 * @param {string} src
 * @returns {Promise<HTMLImageElement>}
 */
export function loadImage(src) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('图片加载失败'));
    img.src = src;
  });
}

/**
 * Convert a Canvas to Blob.
 * @param {HTMLCanvasElement} canvas
 * @param {string} [mime='image/png']
 * @param {number} [quality]
 * @returns {Promise<Blob>}
 */
function canvasToBlob(canvas, mime = 'image/png', quality = undefined) {
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => {
        if (blob) resolve(blob);
        else reject(new Error('生成图片数据失败'));
      },
      mime,
      quality
    );
  });
}

/**
 * Render an image URL to PNG Blob via Canvas.
 * @param {string} url
 * @returns {Promise<Blob>}
 */
export async function imageToPngBlob(url) {
  const img = await loadImage(url);
  const w = Math.max(1, img.naturalWidth || img.width);
  const h = Math.max(1, img.naturalHeight || img.height);
  const canvas = document.createElement('canvas');
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 Canvas');
  ctx.drawImage(img, 0, 0, w, h);
  return canvasToBlob(canvas, 'image/png');
}

/**
 * Write PNG blob (or promise of PNG blob) to clipboard.
 * @param {Promise<Blob> | Blob} blobOrPromise
 */
async function writePngToClipboard(blobOrPromise) {
  try {
    const item = new window.ClipboardItem({ 'image/png': blobOrPromise });
    await navigator.clipboard.write([item]);
  } catch {
    const resolved = await blobOrPromise;
    const item = new window.ClipboardItem({ 'image/png': resolved });
    await navigator.clipboard.write([item]);
  }
}

/**
 * Copy a single asset image per Spec 19.8:
 * - Non-HTTPS / unsupported clipboard -> downloads file and explains why.
 * - Animated image -> copies static frame via Canvas and reminds user about downloading/copying link.
 * @param {{ url: string, is_animated?: boolean, mime_type?: string }} asset
 * @param {{ filename?: string, notify?: typeof showToast }} [options]
 * @returns {Promise<{ mode: 'copied' | 'downloaded' }>}
 */
export async function copyAssetImage(asset, options = {}) {
  const notify = options.notify || showToast;
  if (!window.isSecureContext) {
    downloadUrl(asset.url, options.filename);
    notify('当前为非 HTTPS 环境（局域网 HTTP），浏览器限制直接复制图片，已改为下载原图', 'warning', 4200);
    return { mode: 'downloaded' };
  }
  if (!canWriteImageClipboard()) {
    downloadUrl(asset.url, options.filename);
    notify('当前浏览器不支持复制图片到剪贴板，已改为下载原图', 'warning', 3800);
    return { mode: 'downloaded' };
  }

  await writePngToClipboard(imageToPngBlob(asset.url));
  if (asset.is_animated) {
    notify('复制后会变成静态图；如需保留动图请使用“下载原图”或“复制链接”', 'info', 4200);
  } else {
    notify('图片已复制到剪贴板', 'success');
  }
  return { mode: 'copied' };
}

/**
 * Stitch multiple image URLs vertically into a single PNG Blob.
 * Enforces Spec 19.8 limits: each side <= 16384px, total pixels <= 16,000,000.
 * @param {string[]} urls
 * @param {{ gap?: number, background?: string }} [options]
 * @returns {Promise<{ blob: Blob, width: number, height: number, scaled: boolean }>}
 */
export async function stitchImages(urls, options = {}) {
  if (!urls || urls.length === 0) {
    throw new Error('没有可拼接的图片');
  }
  const gap = options.gap ?? 0;
  const background = options.background ?? '#ffffff';
  const images = await Promise.all(urls.map((u) => loadImage(u)));

  const baseWidth = Math.max(...images.map((img) => Math.max(1, img.naturalWidth || img.width)));
  const normHeights = images.map((img) => {
    const iw = Math.max(1, img.naturalWidth || img.width);
    const ih = Math.max(1, img.naturalHeight || img.height);
    return (ih / iw) * baseWidth;
  });
  const baseHeight = normHeights.reduce((sum, h) => sum + h, 0) + gap * Math.max(0, images.length - 1);

  const scaleSideW = MAX_STITCH_SIDE / baseWidth;
  const scaleSideH = MAX_STITCH_SIDE / baseHeight;
  const scalePixels = Math.sqrt(MAX_STITCH_PIXELS / (baseWidth * baseHeight));
  const scale = Math.min(1, scaleSideW, scaleSideH, scalePixels);

  const finalWidth = Math.max(1, Math.floor(baseWidth * scale));
  const finalGap = Math.floor(gap * scale);
  const scaledHeights = normHeights.map((h) => Math.max(1, Math.round(h * scale)));
  const finalHeight = Math.min(
    MAX_STITCH_SIDE,
    scaledHeights.reduce((sum, h) => sum + h, 0) + finalGap * Math.max(0, images.length - 1)
  );

  const canvas = document.createElement('canvas');
  canvas.width = finalWidth;
  canvas.height = Math.max(1, finalHeight);
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('浏览器不支持 Canvas');

  ctx.fillStyle = background;
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  let y = 0;
  for (let i = 0; i < images.length; i += 1) {
    const drawH = scaledHeights[i];
    ctx.drawImage(images[i], 0, y, finalWidth, drawH);
    y += drawH + finalGap;
  }

  const blob = await canvasToBlob(canvas, 'image/png');
  return {
    blob,
    width: canvas.width,
    height: canvas.height,
    scaled: scale < 0.999,
  };
}

/**
 * Stitch multiple assets vertically and either copy to clipboard or download.
 * @param {Array<{ url: string }>} assets
 * @param {{ mode?: 'copy' | 'download', filename?: string, notify?: typeof showToast }} [options]
 */
export async function stitchAndOutput(assets, options = {}) {
  const notify = options.notify || showToast;
  const mode = options.mode || 'copy';
  const filename = options.filename || 'meme-stitched.png';
  const urls = assets.map((a) => a.url);

  if (mode === 'download') {
    const { blob, scaled } = await stitchImages(urls);
    downloadBlob(blob, filename);
    notify(scaled ? '长图已按像素上限等比缩小并开始下载' : '拼接长图已开始下载', 'success');
    return;
  }

  if (!window.isSecureContext) {
    const { blob } = await stitchImages(urls);
    downloadBlob(blob, filename);
    notify('当前为非 HTTPS 环境，无法写入剪贴板，已改为下载拼接长图', 'warning', 4200);
    return;
  }

  if (!canWriteImageClipboard()) {
    const { blob } = await stitchImages(urls);
    downloadBlob(blob, filename);
    notify('当前浏览器不支持复制图片，已改为下载拼接长图', 'warning', 3800);
    return;
  }

  let wasScaled = false;
  const blobPromise = stitchImages(urls).then((res) => {
    wasScaled = res.scaled;
    return res.blob;
  });
  await writePngToClipboard(blobPromise);
  notify(wasScaled ? '长图已按像素上限等比缩小并复制到剪贴板' : '拼接长图已复制到剪贴板', 'success');
}

/**
 * Resize a local File/Blob so short side <= 128px and encode as JPEG (<= 1MB) for reverse image search (Spec 19.9).
 * @param {Blob} file
 * @param {number} [shortSide=128]
 * @returns {Promise<Blob>}
 */
export async function resizeImageForSearch(file, shortSide = 128) {
  const objUrl = URL.createObjectURL(file);
  try {
    const img = await loadImage(objUrl);
    const iw = Math.max(1, img.naturalWidth || img.width);
    const ih = Math.max(1, img.naturalHeight || img.height);
    const currentShort = Math.min(iw, ih);
    const scale = currentShort > shortSide ? shortSide / currentShort : 1;
    const tw = Math.max(1, Math.round(iw * scale));
    const th = Math.max(1, Math.round(ih * scale));

    const canvas = document.createElement('canvas');
    canvas.width = tw;
    canvas.height = th;
    const ctx = canvas.getContext('2d');
    if (!ctx) throw new Error('浏览器不支持 Canvas');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, tw, th);
    ctx.drawImage(img, 0, 0, tw, th);
    return await canvasToBlob(canvas, 'image/jpeg', 0.86);
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}
