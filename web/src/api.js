// 统一 API 客户端：JWT、错误处理、请求 ID 透传。
const TOKEN_KEY = 'rag_token'
const BASE = '/api'

export const getToken = () => localStorage.getItem(TOKEN_KEY) || ''
export const setToken = (t) => localStorage.setItem(TOKEN_KEY, t)
export const clearToken = () => localStorage.removeItem(TOKEN_KEY)

async function request(path, opts = {}) {
  const token = getToken()
  const res = await fetch(BASE + path, {
    ...opts,
    headers: {
      ...(opts.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
      Authorization: token ? `Bearer ${token}` : '',
      ...(opts.headers || {})
    }
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`)
  return data
}

export async function ensureLogin(dept = ['dept_tech']) {
  const res = await fetch(`${BASE}/auth/dev/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dept })
  })
  const data = await res.json()
  if (!res.ok) throw new Error(data.detail || '登录失败')
  setToken(data.access_token)
  return data
}

export const health = () => request('/health')
export const chat = (query, traceId) => request('/chat', {
  method: 'POST', body: JSON.stringify({ query, ...(traceId ? { trace_id: traceId } : {}) })
})
export const search = (query, topK, dept) => request('/search', {
  method: 'POST', body: JSON.stringify({ query, top_k: topK || 10, dept: dept || [] })
})
export const getTrace = (id) => request(`/trace/${id}`)
export const listDocs = () => request('/docs')
export const getMetrics = () => request('/metrics')
export const getBadCases = () => request('/eval/badcases')
export const sendFeedback = (traceId, label, comment) => request('/feedback', {
  method: 'POST', body: JSON.stringify({ trace_id: traceId, feedback: label, comment: comment || '' })
})
export const archiveTraces = () => request('/admin/archive-traces', { method: 'POST' })
export const getConfig = () => request('/admin/config')
export const setConfig = (patch) => request('/admin/config', {
  method: 'POST', body: JSON.stringify(patch)
})
export const deleteDoc = (docId) => request(`/docs/${docId}`, { method: 'DELETE' })
export const updateDocDept = (docId, dept) => request(`/docs/${docId}/dept`, {
  method: 'PATCH', body: JSON.stringify({ dept })
})

export function upload(file, dept) {
  const form = new FormData()
  form.append('file', file)
  form.append('dept', JSON.stringify(dept))   // Form 字段（后端主通道）
  return request(`/upload?dept=${encodeURIComponent(JSON.stringify(dept))}`, {
    method: 'POST', body: form
  })
}
