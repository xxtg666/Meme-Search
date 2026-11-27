/**
 * Shared date/time, relative time, duration (ETA), and file size formatters.
 * Fixes B-11: properly handles ISO-8601 UTC strings with or without trailing 'Z'
 * without hardcoded timezone offsets.
 */

const TZ_SUFFIX_RE = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;

/**
 * Parse a UTC timestamp string (e.g. "2026-11-27T01:20:53Z" or "2026-11-27 01:20:53")
 * into a Date instance.
 * @param {string | number | Date | null | undefined} value
 * @returns {Date | null}
 */
export function parseUtcDate(value) {
  if (value === null || value === undefined || value === '') return null;
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  if (typeof value === 'number') {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  let s = String(value).trim();
  if (!s) return null;
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s)) {
    s = s.replace(' ', 'T');
  }
  if (!TZ_SUFFIX_RE.test(s)) {
    s += 'Z';
  }
  const d = new Date(s);
  return Number.isNaN(d.getTime()) ? null : d;
}

/**
 * Pad a number to 2 digits.
 * @param {number} n
 */
function pad2(n) {
  return String(n).padStart(2, '0');
}

/**
 * Format a UTC timestamp into local date-time string `YYYY-MM-DD HH:mm` (or `HH:mm:ss`).
 * @param {string | number | Date | null | undefined} value
 * @param {{ seconds?: boolean }} [options]
 * @returns {string}
 */
export function formatLocalTime(value, options = {}) {
  const d = parseUtcDate(value);
  if (!d) return '';
  const yyyy = d.getFullYear();
  const mm = pad2(d.getMonth() + 1);
  const dd = pad2(d.getDate());
  const hh = pad2(d.getHours());
  const mi = pad2(d.getMinutes());
  if (options.seconds) {
    return `${yyyy}-${mm}-${dd} ${hh}:${mi}:${pad2(d.getSeconds())}`;
  }
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
}

/**
 * Format a UTC timestamp into local `HH:mm:ss` (useful for live log lines).
 * @param {string | number | Date | null | undefined} value
 * @returns {string}
 */
export function formatTimeOnly(value) {
  const d = parseUtcDate(value);
  if (!d) return '';
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

/**
 * Format a UTC timestamp as relative Chinese text ("刚刚", "x 分钟前", "x 小时前", ...).
 * @param {string | number | Date | null | undefined} value
 * @param {number} [nowMs=Date.now()]
 * @returns {string}
 */
export function formatRelativeTime(value, nowMs = Date.now()) {
  const d = parseUtcDate(value);
  if (!d) return '';
  const diffSec = Math.floor((nowMs - d.getTime()) / 1000);
  if (diffSec < 60) return '刚刚';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} 分钟前`;
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) return `${diffHour} 小时前`;
  const diffDay = Math.floor(diffHour / 24);
  if (diffDay < 30) return `${diffDay} 天前`;
  const diffMonth = Math.floor(diffDay / 30);
  if (diffMonth < 12) return `${diffMonth} 个月前`;
  const diffYear = Math.floor(diffDay / 365);
  return `${Math.max(1, diffYear)} 年前`;
}

/**
 * Format duration in seconds per CONVENTIONS section 2:
 * `<1 分钟` / `N 分钟` / `N 小时 M 分钟`.
 * @param {number | null | undefined} seconds
 * @returns {string}
 */
export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return '';
  }
  if (seconds < 60) {
    return '<1 分钟';
  }
  const totalMinutes = Math.max(1, Math.round(seconds / 60));
  if (totalMinutes < 60) {
    return `${totalMinutes} 分钟`;
  }
  const hours = Math.floor(totalMinutes / 60);
  const mins = totalMinutes % 60;
  return `${hours} 小时 ${mins} 分钟`;
}

/**
 * Format byte count into human-readable units.
 * @param {number | null | undefined} bytes
 * @returns {string}
 */
export function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) return '';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(kb >= 100 ? 0 : 1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(mb >= 100 ? 0 : 2)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}
