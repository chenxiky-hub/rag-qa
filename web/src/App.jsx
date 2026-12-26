import React, { useEffect, useState } from 'react'
import { NavLink, Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { ensureLogin, getToken, health, loginDev, clearToken } from './api.js'
import { FeedbackHost } from './ui.jsx'
import Login from './pages/Login.jsx'
import Chat from './pages/Chat.jsx'
import Knowledge from './pages/Knowledge.jsx'
import Eval from './pages/Eval.jsx'
import Admin from './pages/Admin.jsx'
import Developers from './pages/Developers.jsx'

const NAV = [
  { to: '/chat', label: '问答', icon: '💬' },
  { to: '/knowledge', label: '知识库', icon: '📚' },
  { to: '/eval', label: '评测与归因', icon: '📈' },
  { to: '/developers', label: '开发者中心', icon: '🔌' },
  { to: '/admin', label: '管理', icon: '⚙️' }
]

export default function App() {
  const [ready, setReady] = useState(false)
  const [mode, setMode] = useState(null)
  const [user, setUser] = useState(null)
  const [dept, setDept] = useState('dept_tech')
  const [error, setError] = useState('')
  const loc = useLocation()
  const onLoginPage = loc.pathname === '/login'

  async function login(nextDept) {
    const d = (nextDept || dept).split(',').map(s => s.trim()).filter(Boolean)
    try {
      const r = await ensureLogin(d)
      setUser(r.user)
      setError('')
    } catch (e) { setError('登录失败：' + e.message) }
  }

  // 登录页用：写入用户并跳回登录前想去的页面（?from=）
  function navToFrom() {
    const from = new URLSearchParams(window.location.search).get('from') || '/chat'
    window.history.replaceState(null, '', from)
    setUser(u => u)   // 触发路由守卫放行
    // 强制重渲染路由：直接 navigate 由 Login 页完成（这里只兜底）
    if (!window.location.pathname.startsWith(from)) {
      window.location.href = from
    }
  }

  useEffect(() => {
    ;(async () => {
      try { setMode(await health()) } catch (e) { setError('后端未就绪：' + e.message) }
      // OAuth 回跳（authCode）仍走自动分流（无可交互登录语境）；dev 模式不再静默
      // 登录——去 /login 让用户选身份。已持有令牌则直接恢复会话。
      const q = new URLSearchParams(window.location.search)
      const isDingtalk = mode?.backends?.auth === 'dingtalk'
      if (getToken()) {
        await login()
      } else if (isDingtalk && (q.get('authCode') || (q.get('demo') === '1'))) {
        await login()
      }
      setReady(true)
    })()
    // 30s 轮询：切模式/改配置后左侧状态自动更新，不再依赖手动刷新页面
    const timer = setInterval(async () => {
      try { setMode(await health()) } catch { /* 后端短暂不可用不弹错 */ }
    }, 30000)
    return () => clearInterval(timer)
  }, [])

  if (!ready && error) {
    return <div className="fatal"><h2>服务未就绪</h2><p>{error}</p>
      <p className="hint">确认后端已启动，且 Vite 的 /api 代理指向它。</p></div>
  }

  const dingtalkMode = mode?.backends?.auth === 'dingtalk'

  // 登录页独占全屏：不渲染应用壳（侧栏/主区），登录后才进入壳
  if (onLoginPage) {
    return <>
      <FeedbackHost />
      <Routes>
        <Route path="/login" element={<Login onLogin={u => { setUser(u); navToFrom() }} />} />
        <Route path="*" element={<Navigate to="/login" replace />} />
      </Routes>
    </>
  }

  return (
    <div className="app">
      <FeedbackHost />
      <aside className="nav">
        <div className="brand"><span className="logo">R</span>
          <div><b>企业知识助手</b><small>Context Supply Layer</small></div></div>
        <nav>
          {NAV.map(n => <NavLink key={n.to} to={n.to} className={({ isActive }) => isActive ? 'active' : ''}>
            <span>{n.icon}</span>{n.label}</NavLink>)}
        </nav>
        <div className="nav-foot">
          <div className="mode">
            {mode ? <>
              <span>{mode.backends.storage}</span> · <span>{mode.backends.embed}</span><br />
              <span>{mode.backends.llm}</span> · <span>{mode.backends.auth}</span>
              <small>dim {mode.embed_dim} · {mode.status}</small>
              {mode.config_issues?.length > 0 && <div className="warn">⚠ {mode.config_issues.length} 项配置告警</div>}
            </> : '读取中…'}
          </div>
          {user && <div className="who">
            {user.user_id}<br />
            <small>部门 {(user.dept || []).join(', ') || '无'} · {user.role}</small>
            <button className="link" style={{ display: 'block', margin: '6px auto 0' }}
              onClick={async () => {
                clearToken(); setUser(null)
              }}>退出登录</button>
          </div>}
        </div>
      </aside>
      <main className="content">
        {error && <div className="banner">{error}</div>}
        <Routes>
          <Route path="/login" element={<Navigate to="/chat" replace />} />
          <Route path="/" element={user ? <Navigate to="/chat" replace /> : <Navigate to="/login" replace />} />
          <Route path="/chat" element={user ? <Chat /> : <Navigate to="/login" replace />} />
          <Route path="/knowledge" element={user ? <Knowledge dept={dept} /> : <Navigate to="/login" replace />} />
          <Route path="/eval" element={user ? <Eval /> : <Navigate to="/login" replace />} />
          <Route path="/developers" element={user ? <Developers /> : <Navigate to="/login" replace />} />
          <Route path="/admin" element={user ? <Admin mode={mode} /> : <Navigate to="/login" replace />} />
          <Route path="*" element={<Navigate to={user ? '/chat' : '/login'} replace />} />
        </Routes>
      </main>
    </div>
  )
}
