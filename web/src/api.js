// 统一 API 客户端：JWT、错误处理、请求 ID 透传、钉钉登录编排。
const TOKEN_KEY = 'rag_token'
const BASE = '/api'

export const getToken = () => localStorage.getItem(TOKEN_KEY) || ''
export const setToken = (t) => localStorage.setItem(TOKEN_KEY, t)
export const clearToken = () => localStorage.removeItem(TOKEN_KEY)

// 钉钉 SDK 动态加载(官方 jsapi,免登用);加载失败=非钉钉环境
let ddSdkPromise = null
function loadDingTalkSdk() {
  if (ddSdkPromise) return ddSdkPromise
  ddSdkPromise = new Promise((resolve) => {
    if (window.dd) return resolve(window.dd)
    const s = document.createElement('script')
    s.src = 'https://g.alicdn.com/dingding/dingtalk-jsapi/3.0.25/dingtalk.open.js'
    s.onload = () => resolve(window.dd)
    s.onerror = () => resolve(null)
    document.head.appendChild(s)
  })
  return ddSdkPromise
}

// 钉钉端内环境判定:UA 含 DingTalk 即端内(免登),否则浏览器(扫码/dev)
export const isDingTalkEnv = () =>
  typeof navigator !== 'undefined' && /DingTalk/i.test(navigator.userAgent)

export async function dingtalkInAppLogin() {
  const dd = await loadDingTalkSdk()
  if (!dd?.requestAuthCode) throw new Error('钉钉 JSAPI 加载失败')
  const corpId = new URLSearchParams(location.search).get('corpId') || ''
  const code = await new Promise((resolve, reject) => {
    dd.requestAuthCode({
      corpId,
      onSuccess: (r) => resolve(r.code),
      onFail: (e) => reject(new Error('免登失败: ' + (e?.errorMessage || '未知')))
    })
  })
  return loginByCode(code, 'in_app')
}

async function loginByCode(code, source) {
  const res = await fetch(`${BASE}/auth/dingtalk/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code, source })
  })
  const data = await res.json()
  if (!res.ok) throw new Error(data.detail || '钉钉登录失败')
  setToken(data.access_token)
  return data
}

async function devLogin(dept = ['dept_tech']) {
  const res = await fetch(`${BASE}/auth/dev/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dept })
  })
  const data = await res.json()
  if (!res.ok) throw new Error(data.detail || '登录失败')
  setToken(data.access_token)
  return data
}

// ---- 登录原语（Login 页与自动登录共用）----
export async function probeAuth() {
  // 探后端鉴权模式 + 演示通道状态（Login 页据此渲染三种形态）
  try {
    const h = await fetch(`${BASE}/health`).then(r => r.json())
    return { mode: h?.auth || 'dev', demoAllowed: !!(h?.demo_login?.allowed) }
  } catch { return { mode: 'dev', demoAllowed: false } }
}

export async function loginDev(dept = ['dept_tech']) {
  const res = await fetch(`${BASE}/auth/dev/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dept })
  })
  const data = await res.json()
  if (!res.ok) throw new Error(data.detail || '登录失败')
  setToken(data.access_token)
  return data
}

export async function gotoDingTalkAuthorize() {
  const { url } = await fetch(`${BASE}/auth/dingtalk/url`).then(r => r.json())
  if (!url) throw new Error('后端未配置钉钉授权页参数')
  location.href = url                    // 跳官方授权页，回来带 authCode
  return new Promise(() => {})           // 页面即将跳转，挂起等待
}

/**
 * 登录统一入口,按环境分流:
 * - 钉钉端内:jsapi 免登拿 code → /auth/dingtalk/login
 * - 钉钉模式浏览器:跳官方授权页,回调携带 ?authCode= 再换令牌
 * - dev 模式:假用户登录(本地开发/演示)
 * backend 感知:先探 /health 的 auth 模式,失败回退 dev。
 */
export async function ensureLogin(dept = ['dept_tech']) {
  // 1) OAuth2 回跳:URL 带 authCode 直接换令牌(端外扫码第二段)
  const q = new URLSearchParams(location.search)
  const authCode = q.get('authCode')
  if (authCode) {
    history.replaceState(null, '', location.pathname)   // 清掉回跳参数
    return loginByCode(authCode, 'browser')
  }
  // 2) 探后端鉴权模式
  const { mode: authMode, demoAllowed } = await probeAuth()
  // 3) 分流
  if (authMode === 'dingtalk') {
    if (isDingTalkEnv()) return dingtalkInAppLogin()
    // 演示通道：后端开了 ALLOW_DEMO_LOGIN 且 URL 显式带 ?demo=1（不默认展示，
    // 演示者分享带参链接即可进入固定演示账号；正常用户看不到任何假登录入口）
    if (demoAllowed && q.get('demo') === '1') {
      return loginDev(['dept_tech'])
    }
    return gotoDingTalkAuthorize()
  }
  return loginDev(dept)
}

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
  if (res.status === 401) clearToken()          // 令牌过期/无效:清掉重新登录
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`)
  return data
}

export const health = () => request('/health')
export const chat = (query, traceId, sessionId) => request('/chat', {
  method: 'POST', body: JSON.stringify({
    query, ...(traceId ? { trace_id: traceId } : {}), ...(sessionId ? { session_id: sessionId } : {})
  })
})
export const search = (query, topK, dept) => request('/search', {
  method: 'POST', body: JSON.stringify({ query, top_k: topK || 10, dept: dept || [] })
})
export const getTrace = (id) => request(`/trace/${id}`)
export const listSessions = (q = '', page = 1, pageSize = 10) =>
  request(`/sessions?q=${encodeURIComponent(q)}&page=${page}&page_size=${pageSize}`)
export const getSessionMessages = (sid, limit = 200) => request(`/sessions/${sid}/messages?limit=${limit}`)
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
export const getSecurity = () => request('/admin/security')
export const setDingTalkCredentials = (c) => request('/admin/security/dingtalk-credentials', {
  method: 'POST', body: JSON.stringify(c)
})
export const switchAuthMode = () => request('/admin/security/switch-auth', { method: 'POST' })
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
