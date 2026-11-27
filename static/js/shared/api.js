/**
 * Shared HTTP API client (same-origin cookie auth + structured ApiError).
 */

export class ApiError extends Error {
  /**
   * @param {number} status
   * @param {string} message
   * @param {unknown} data
   */
  constructor(status, message, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

/**
 * Build a URL string with query parameters, omitting null/undefined/empty string values.
 * @param {string} path
 * @param {Record<string, unknown>} [params]
 * @returns {string}
 */
export function buildUrl(path, params) {
  if (!params || typeof params !== 'object') return path;
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue;
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item !== undefined && item !== null && item !== '') {
          search.append(key, String(item));
        }
      }
    } else {
      search.set(key, String(value));
    }
  }
  const qs = search.toString();
  if (!qs) return path;
  return path.includes('?') ? `${path}&${qs}` : `${path}?${qs}`;
}

/**
 * Extract human-readable message from FastAPI error payload.
 * @param {number} status
 * @param {unknown} data
 * @returns {string}
 */
function extractErrorMessage(status, data) {
  if (data && typeof data === 'object') {
    const detail = /** @type {Record<string, unknown>} */ (data).detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (Array.isArray(detail) && detail.length > 0) {
      return detail
        .map((item) => (item && typeof item === 'object' && 'msg' in item ? String(item.msg) : JSON.stringify(item)))
        .join('；');
    }
    if (detail && typeof detail === 'object' && 'message' in detail) {
      return String(/** @type {Record<string, unknown>} */ (detail).message);
    }
    const msg = /** @type {Record<string, unknown>} */ (data).message;
    if (typeof msg === 'string' && msg.trim()) return msg;
  }
  if (typeof data === 'string' && data.trim()) return data.slice(0, 200);
  if (status === 401) return '未登录或会话已失效';
  if (status === 404) return '请求的资源不存在';
  if (status === 413) return '上传文件体积超出限制';
  return `请求失败 (HTTP ${status})`;
}

/**
 * Perform an HTTP request with same-origin credentials.
 * @param {string} path
 * @param {{
 *   method?: string,
 *   params?: Record<string, unknown>,
 *   json?: unknown,
 *   body?: BodyInit | null,
 *   headers?: Record<string, string>,
 *   signal?: AbortSignal,
 * }} [options]
 * @returns {Promise<any>}
 */
export async function request(path, options = {}) {
  const {
    method = 'GET',
    params,
    json,
    body,
    headers = {},
    signal,
  } = options;

  const url = buildUrl(path, params);
  const reqHeaders = new Headers(headers);
  /** @type {BodyInit | undefined} */
  let reqBody = body ?? undefined;

  if (json !== undefined) {
    if (!reqHeaders.has('Content-Type')) {
      reqHeaders.set('Content-Type', 'application/json');
    }
    reqBody = JSON.stringify(json);
  }

  const response = await fetch(url, {
    method,
    headers: reqHeaders,
    body: reqBody,
    credentials: 'same-origin',
    signal,
  });

  if (response.status === 204) {
    return null;
  }

  const contentType = response.headers.get('content-type') || '';
  let payload = null;
  if (contentType.includes('application/json')) {
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
  } else {
    payload = await response.text();
  }

  if (!response.ok) {
    throw new ApiError(response.status, extractErrorMessage(response.status, payload), payload);
  }

  return payload;
}

/**
 * @param {string} path
 * @param {Record<string, unknown>} [params]
 * @param {{ signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiGet(path, params, options = {}) {
  return request(path, { ...options, method: 'GET', params });
}

/**
 * @param {string} path
 * @param {unknown} [data]
 * @param {{ params?: Record<string, unknown>, signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiPost(path, data, options = {}) {
  if (data instanceof FormData) {
    return request(path, { ...options, method: 'POST', body: data });
  }
  return request(path, { ...options, method: 'POST', json: data });
}

/**
 * @param {string} path
 * @param {unknown} [data]
 * @param {{ params?: Record<string, unknown>, signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiPut(path, data, options = {}) {
  return request(path, { ...options, method: 'PUT', json: data });
}

/**
 * @param {string} path
 * @param {unknown} [data]
 * @param {{ params?: Record<string, unknown>, signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiPatch(path, data, options = {}) {
  return request(path, { ...options, method: 'PATCH', json: data });
}

/**
 * @param {string} path
 * @param {Record<string, unknown>} [params]
 * @param {{ json?: unknown, signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiDelete(path, params, options = {}) {
  return request(path, { ...options, method: 'DELETE', params });
}

/**
 * @param {string} path
 * @param {FormData} formData
 * @param {{ params?: Record<string, unknown>, signal?: AbortSignal, headers?: Record<string, string> }} [options]
 */
export function apiUpload(path, formData, options = {}) {
  return request(path, { ...options, method: 'POST', body: formData });
}

export const api = {
  request,
  get: apiGet,
  post: apiPost,
  put: apiPut,
  patch: apiPatch,
  delete: apiDelete,
  upload: apiUpload,
  buildUrl,
  ApiError,
};
