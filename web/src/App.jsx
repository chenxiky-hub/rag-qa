import React, { useEffect, useState } from 'react'
import { NavLink, Navigate, Route, Routes } from 'react-router-dom'
import { ensureLogin, getToken, health } from './api.js'
import { FeedbackHost } from './ui.jsx'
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

  async function login(nextDept) {
    const d = (nextDept || dept).split(',').map(s => s.trim()).filter(Boolean)
    try {
      const r = await ensureLogin(d)
      setUser(r.user)
      setError('')
    } catch (e) { setError('登录失败：' + e.message) }
  }

  useEffect(() => {
    ;(async () => {
      try { setMode(await health()) } catch (e) { setError('后端未就绪：' + e.message) }
      await login()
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
          {dingtalkMode
            ? <div className="who">
                {user?.user_id || '钉钉登录中…'}<br />
                <small>{user ? `部门 ${(user.dept || []).join(', ') || '无'} · ${user.role}` : '端内免登/扫码授权'}</small>
              </div>
            : <>
                <label className="dept-label">当前部门（dev 模式）</label>
                <input value={dept} onChange={e => setDept(e.target.value)} />
                <button onClick={() => login()}>切换身份</button>
                {user && <div className="who">{user.user_id}<br /><small>{user.dept.join(', ')} · {user.role}</small></div>}
              </>}
        </div>
      </aside>
      <main className="content">
        {error && <div className="banner">{error}</div>}
        <Routes>
          <Route path="/" element={<Navigate to="/chat" replace />} />
          <Route path="/chat" element={<Chat />} />
          <Route path="/knowledge" element={<Knowledge dept={dept} />} />
          <Route path="/eval" element={<Eval />} />
          <Route path="/developers" element={<Developers />} />
          <Route path="/admin" element={<Admin mode={mode} />} />
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </main>
    </div>
  )
}
