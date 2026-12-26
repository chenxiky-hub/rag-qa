import React, { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { probeAuth, loginDev, dingtalkInAppLogin, gotoDingTalkAuthorize,
         isDingTalkEnv, loginByCode, getToken } from '../api.js'
import { toast } from '../ui.jsx'

// 登录页：左右分屏企业级布局 + 登录方式选择。
// 左：品牌/产品价值展示（渐变品牌底）。右：登录方式（按后端 auth 模式给选项）。
// 钉钉按钮智能分流：端内 → jsapi 免登；端外 → 官方授权页（扫码）。
// 演示通道：钉钉模式下 ALLOW_DEMO_LOGIN 开且 ?demo=1 才出现（固定身份+审计）。
// OAuth 回跳（?authCode=）不走本页交互——App 层 ensureLogin 自动处理。

const DEPTS = [
  { id: ['dept_tech'], label: '技术部', desc: '技术文档 · 架构资料' },
  { id: ['dept_hr'], label: '人事部', desc: '制度 · 考勤 · 报销' },
  { id: ['dept_tech', 'dept_hr'], label: '双部门', desc: '演示权限交集效果' },
]

export default function Login({ onLogin }) {
  const [info, setInfo] = useState(null)          // {mode, demoAllowed}
  const [tab, setTab] = useState(null)            // null=未选定；'dingtalk' | 'demo'
  const [sel, setSel] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [ddHint, setDdHint] = useState('')
  const nav = useNavigate()
  const loc = useLocation()
  const from = new URLSearchParams(loc.search).get('from') || '/chat'

  useEffect(() => {
    if (getToken()) { nav('/chat', { replace: true }); return }
    probeAuth().then(v => {
      setInfo(v)
      // 默认选中项：始终「钉钉登录（生产）」优先——用户先看到生产形态
      setTab('dingtalk')
    })
  }, [])

  async function finish(r) {
    onLogin?.(r?.user)
    nav(from.startsWith('/') ? from : '/chat', { replace: true })
  }

  async function doDemo(deptIdx) {
    setBusy(true); setErr('')
    try {
      const r = await loginDev(DEPTS[deptIdx].id)
      toast(`已以「${DEPTS[deptIdx].label}」演示身份进入`, 'success')
      await finish(r)
    } catch (e) { setErr(`演示登录失败：${e.message}`) }
    finally { setBusy(false) }
  }

  async function doDingTalk() {
    setBusy(true); setErr(''); setDdHint('')
    try {
      if (isDingTalkEnv()) {
        setDdHint('检测到钉钉端内环境，正在免登…')
        const r = await dingtalkInAppLogin()
        await finish(r)
      } else {
        setDdHint('未检测到钉钉客户端，跳转扫码授权…')
        await gotoDingTalkAuthorize()   // 跳官方授权页（页面即将离开）
      }
    } catch (e) {
      setErr(`钉钉登录失败：${e.message}`); setDdHint('')
    } finally { setBusy(false) }
  }

  const mode = info?.mode
  const demoVisible = mode === 'dingtalk'
    ? info?.demoAllowed && new URLSearchParams(loc.search).get('demo') === '1'
    : true   // dev 模式本身即演示形态
  const showDemo = mode !== null && demoVisible
  const showDingTalk = mode === 'dingtalk'

  return (
    <div className="login-page">
      <div className="login-wrap">
        {/* 品牌条：公司+项目名（页顶居左，企业软件惯例位置） */}
        <div className="login-brandbar">
          <span className="logo">R</span>
          <div><b>企业知识助手</b><small>晨溪科技 · RAG Knowledge QA</small></div>
        </div>

        {/* 居中登录卡：白色全屏背景上的唯一主体（Superset/GitLab 同派） */}
        <div className="login-cardbox">
          <h2>登录</h2>
          <p className="login-sub">{mode === 'dingtalk' ? '企业统一身份认证（钉钉）'
            : mode === 'dev' ? '开发演示模式——选择部门身份进入'
            : '正在探测认证模式…'}</p>
          {err && <div className="banner" style={{ margin: '0 0 12px' }}>{err}</div>}

          {/* 登录方式选择：始终提供两项。钉钉=生产登录（按后端模式自动分流）；
              演示=本地开发/体验。生产模式下钉钉为默认选中。 */}
          {mode &&
            <div className="login-tabs">
              <button className={tab === 'dingtalk' ? 'on' : ''}
                onClick={() => setTab('dingtalk')}>
                <span className="dd-logo">钉</span> 钉钉登录（生产）</button>
              <button className={tab === 'demo' ? 'on' : ''}
                onClick={() => setTab('demo')}>
                <span className="tab-ico">◆</span> 演示模式（dev）</button>
            </div>}

          {/* 钉钉方式：智能识别环境。后端已是 dingtalk → 正常走；仍是 dev →
              按钮可用但点击时提示「需管理员在 Admin 页切换后端认证模式」，
              让用户先看到生产登录的形态（这正是本页方式选择器的意义）。 */}
          {tab === 'dingtalk' &&
            <div className="login-body">
              <button className="primary login-btn dd" disabled={busy} onClick={doDingTalk}>
                <span className="dd-logo">钉</span>
                {busy ? '正在登录…' : '钉钉一键登录'}</button>
              <p className="hint" style={{ margin: '10px 0 0' }}>
                {ddHint || (mode === 'dingtalk'
                  ? '自动识别当前环境：钉钉端内免登直接进入；浏览器环境跳转官方扫码授权。'
                  : <>后端当前为 dev 模式——生产钉钉登录需管理员在 <b>Admin → 生产安全</b> 配置钉钉凭证并切换（<code>ALLOW_DEMO_LOGIN</code> 演示通道见 Admin 同页）。</>)}
              </p>
            </div>}

          {/* 演示方式：部门身份卡片（后端 dev 模式直接可用；dingtalk 模式走 ?demo=1 通道） */}
          {tab === 'demo' &&
            <div className="login-body">
              {mode === 'dingtalk' && !(new URLSearchParams(loc.search).get('demo') === '1')
                ? <p className="hint" style={{ lineHeight: 1.8 }}>
                    钉钉（生产）模式下演示入口默认关闭。管理员可在 <b>Admin → 生产安全</b>
                    开启「演示通道」后，用带 <code>?demo=1</code> 的链接进入固定演示账号。</p>
                : <>
                  <div className="dept-cards">
                    {DEPTS.map((d, i) => (
                      <button key={d.label} className={`dept-card ${i === sel ? 'on' : ''}`}
                        onClick={() => setSel(i)}>
                        <b>{d.label}</b><span>{d.desc}</span>
                      </button>))}
                  </div>
                  <button className="primary login-btn" disabled={busy}
                    onClick={() => doDemo(sel)}>
                    {busy ? '进入中…' : '以演示身份进入'}</button>
                  <p className="hint" style={{ margin: '10px 0 0' }}>
                    演示身份仅用于本地开发与产品体验，部门选择用于展示权限过滤。
                  </p>
                </>}
            </div>}
        </div>

        <div className="login-foot">© 晨溪科技 · RAG Knowledge QA</div>
      </div>
    </div>
  )
}
