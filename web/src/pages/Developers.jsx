import React, { useState } from 'react'
import { getToken } from '../api.js'

// 三方开发者中心：HTTP /search + MCP knowledge_search 的自助接入页。
// 在线调试台调真实 /search（走当前登录用户的 JWT——员工身份体验检索契约；
// 生产第三方的机器认证（服务密钥换短令牌）见「认证」节，不在浏览器发起）。

const TABS = [
  { key: 'quickstart', label: '快速开始' },
  { key: 'auth', label: '认证' },
  { key: 'api', label: 'API 参考' },
  { key: 'mcp', label: 'MCP 接入' },
  { key: 'playground', label: '在线调试台' },
]

function Code({ children }) {
  return <pre className="json" style={{ margin: '6px 0', fontSize: 12 }}>{children}</pre>
}

function CurlSearch() {
  return `curl -X POST http://<host>/auth/service/login \\
  -H "X-Service-Secret: $SERVICE_SHARED_SECRET" \\
  -H "Content-Type: application/json" \\
  -d '{"actor":"partner-xxx","act_as_dept":["dept_tech"],"expires_minutes":5}'

# → {"access_token":"<短时效令牌>", ...}（缓存复用到过期，泄露窗口小）

curl -X POST http://<host>/search \\
  -H "Authorization: Bearer <token>" \\
  -H "Content-Type: application/json" \\
  -d '{"query":"差旅住宿报销标准","top_k":5}'`
}

function McpConfig() {
  return `// Claude Desktop / 任意 MCP 宿主 claude_desktop_config.json：
{
  "mcpServers": {
    "rag-knowledge": {
      "command": "python",
      "args": ["-m", "scripts.mcp_server"],
      "cwd": "<项目根目录>",
      "env": {
        "RAG_API_BASE": "http://<host>",
        "SERVICE_SHARED_SECRET": "<与服务端一致>"
      }
    }
  }
}

// Agent 调用的工具（宿主自动发现）：
//   knowledge_search({ query: "差旅住宿报销标准", top_k: 5, dept: ["dept_tech"] })
//   → { trace_id, total, results: [{ rank, chunk_id, source_doc, page, score, text }] }`
}

export default function Developers() {
  const [tab, setTab] = useState('quickstart')
  const [q, setQ] = useState('差旅住宿报销标准')
  const [topK, setTopK] = useState(5)
  const [resp, setResp] = useState(null)
  const [busy, setBusy] = useState(false)
  const stepIdx = TABS.findIndex(t => t.key === tab)

  async function runPlayground() {
    setBusy(true); setResp(null)
    const t0 = performance.now()
    try {
      const r = await fetch('/api/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${getToken()}` },
        body: JSON.stringify({ query: q, top_k: Number(topK) || 5, dept: [] }),
      })
      const data = await r.json()
      setResp({ ms: Math.round(performance.now() - t0), status: r.status, body: data })
    } catch (e) {
      setResp({ ms: Math.round(performance.now() - t0), status: 0, body: { error: e.message } })
    } finally { setBusy(false) }
  }

  return (
    <div className="page">
      <div className="page-head"><h2>开发者中心</h2>
        <span className="sub">把企业知识作为上下文供应给中台与 Agent · HTTP + MCP 双通道</span></div>

      {/* 分步导航（stepper）：节点+连线；当前步实心高亮，之前步打勾、连线点亮；点击可跳任意步 */}
      <div className="stepper" style={{ margin: '14px 0 18px' }}>
        {TABS.map((t, i) => (
          <React.Fragment key={t.key}>
            {i > 0 && <span className={`step-line ${i <= stepIdx ? 'done' : ''}`} />}
            <span className={`step ${tab === t.key ? 'on' : ''} ${i < stepIdx ? 'done' : ''}`}
              onClick={() => setTab(t.key)}>
              <span className="step-dot">{i < stepIdx ? '✓' : i + 1}</span>
              <span className="step-label">{t.label}</span>
            </span>
          </React.Fragment>
        ))}
      </div>

      {tab === 'quickstart' && <>
        <div className="card" style={{ padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>5 分钟接入</h3>
          <p>本服务对外暴露两个等价的门，共用同一套认证与权限过滤：</p>
          <table className="tbl">
            <thead><tr><th>通道</th><th>适合谁</th><th>入口</th></tr></thead>
            <tbody>
              <tr><td>HTTP <code>/search</code></td><td>中台后端、业务系统、脚本集成（任意语言）</td><td><code>POST /search</code></td></tr>
              <tr><td>MCP 工具</td><td>Agent 宿主（Claude Desktop / 支持 MCP 的框架）</td><td><code>knowledge_search</code>（stdio）</td></tr>
            </tbody>
          </table>
          <h4>① 换短时效令牌（机器身份）</h4>
          <Code>{`POST /auth/service/login`}</Code>
          <h4>② 调检索</h4>
          <Code>{`POST /search  {"query":"...", "top_k":5}`}</Code>
          <p className="hint">响应含 trace_id——任何一次检索都可以在「评测与归因」页用 trace 回放对账。</p>
        </div>
      </>}

      {tab === 'auth' && <>
        <div className="card" style={{ padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>认证模型：服务密钥 → 短时效令牌（on-behalf-of）</h3>
          <ul className="hint" style={{ lineHeight: 1.8 }}>
            <li><b>凭证</b>：<code>SERVICE_SHARED_SECRET</code>（与运维申请，勿入代码/前端）。用它与 <code>X-Service-Secret</code> 头换取<b>短时效服务令牌</b>（默认 1–30 分钟）。</li>
            <li><b>权限范围</b>：登录时用 <code>act_as_dept</code> / <code>act_as_acl</code> 声明<b>终端用户</b>的可见范围（on-behalf-of 模式）。Agent 只能如实代声明，检索结果只含该范围可见文档。</li>
            <li><b>安全红线</b>：令牌不带 <code>act_as_*</code> 直接 403；<b>请求体携带 dept/acl 一律 403</b>——权限只认令牌，防止调用方越权自填。</li>
            <li><b>限流</b>：检索通道独立 QPS 限流（超限 429）；令牌短时效，泄露窗口以分钟计。</li>
          </ul>
          <Code><CurlSearch /></Code>
        </div>
      </>}

      {tab === 'api' && <>
        <div className="card" style={{ padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>API 参考</h3>
          <p className="hint">机器可读契约：<code>GET /openapi.json</code>（OpenAPI 3.1）。</p>
          <table className="tbl">
            <thead><tr><th>方法</th><th>路径</th><th>说明</th><th>错误码</th></tr></thead>
            <tbody>
              <tr><td>POST</td><td><code>/auth/service/login</code></td>
                <td>服务密钥换短令牌；<code>actor</code> 标识调用方，<code>act_as_dept/act_as_acl</code> 声明权限范围，<code>expires_minutes</code> 可选（默认 5）</td>
                <td>401 密钥缺失/错误</td></tr>
              <tr><td>POST</td><td><code>/search</code></td>
                <td>知识检索（不调 LLM）。入参 <code>{'{query, top_k}'}</code>；响应 <code>{'{trace_id, chunks:[{chunk_id,doc_id,source_doc,page,section,score,text}]}'}</code></td>
                <td>401 未认证 · 403 越权/未声明范围 · 429 限流</td></tr>
              <tr><td>GET</td><td><code>/trace/{'{trace_id}'}</code></td>
                <td>单次检索/问答的全链路证据（五层归因），用于对账与排障</td>
                <td>404 不存在 · 需用户令牌</td></tr>
              <tr><td>GET</td><td><code>/health</code></td>
                <td>存活与后端状态（无认证）</td><td>—</td></tr>
            </tbody>
          </table>
          <p className="hint">契约稳定性：<code>/search</code> 响应字段做增量演进——新增字段不通知，删改字段提前公告；建议集成方按字段名消费，不要按位置解构。</p>
        </div>
      </>}

      {tab === 'mcp' && <>
        <div className="card" style={{ padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>MCP 接入（Agent 生态）</h3>
          <p>MCP server 是 <code>/search</code> 的协议封装：同样的服务身份认证、同样的权限红线，Agent 宿主自动发现工具、拿到标准入参 schema。零第三方依赖（纯标准库实现 stdio JSON-RPC）。</p>
          <Code><McpConfig /></Code>
          <h4>工具入参</h4>
          <table className="tbl">
            <thead><tr><th>参数</th><th>必填</th><th>说明</th></tr></thead>
            <tbody>
              <tr><td><code>query</code></td><td>✓</td><td>检索词，建议自包含（避免「它/那个」类代词）</td></tr>
              <tr><td><code>dept</code></td><td>✓</td><td>终端用户部门数组（on-behalf-of 声明；空/缺失 → 工具返回 isError 引导文案，不泄漏数据）</td></tr>
              <tr><td><code>top_k</code></td><td></td><td>1–20，默认 5</td></tr>
            </tbody>
          </table>
          <h4>验证</h4>
          <Code>{`python -m scripts.mcp_server --selftest
# OK 1 initialize 握手 / OK 2 tools/list / OK 3 tools/call 真检索`}</Code>
        </div>
      </>}

      {tab === 'playground' && <>
        <div className="card" style={{ padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>在线调试台</h3>
          <p className="hint">用你当前登录的员工身份直接调真实 <code>/search</code>（浏览器 → 后端，不经第三方令牌——体验请求/响应契约；机器认证见「认证」页）。结果按你所在部门过滤。</p>
          <div className="dev-controls">
            <input className="inp" style={{ flex: 1, minWidth: 260 }} value={q}
              onChange={e => setQ(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && runPlayground()} placeholder="检索词" />
            <label className="hint">top_k</label>
            <select className="inp" style={{ width: 72 }} value={topK}
              onChange={e => setTopK(e.target.value)}>
              {[3, 5, 8, 10, 20].map(n => <option key={n} value={n}>{n}</option>)}
            </select>
            <button className="primary" disabled={busy || !q.trim()}
              onClick={runPlayground}>{busy ? '检索中…' : '发送请求'}</button>
          </div>
          {resp && <>
            <div className="hint" style={{ margin: '10px 0 4px' }}>
              HTTP {resp.status} · {resp.ms}ms · {resp.body?.chunks?.length ?? 0} chunks
              {resp.body?.trace_id && <> · trace <code>{resp.body.trace_id}</code></>}
            </div>
            <Code>{JSON.stringify(resp.body, null, 1).slice(0, 4000)}</Code>
          </>}
          {!resp && <p className="hint" style={{ marginTop: 10 }}>输入检索词点「发送请求」，右侧查看原始 JSON 响应。</p>}
        </div>
      </>}
    </div>
  )
}
