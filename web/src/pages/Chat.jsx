import React, { useState } from 'react'
import { chat, getTrace, sendFeedback, search, getToken,
         listSessions, getSessionMessages } from '../api.js'
import { toast } from '../ui.jsx'

// 气泡内图片缩略条布局
const bubbleImgsStyle = { display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 8 }

// ---------- 五层归因:阶段名 → 中文标题 + 摘要渲染 ----------
const STAGE_NO = { embed: '嵌入', recall_dense: 'L1', recall_sparse: 'L1', fuse_rrf: 'L1',
  rerank: 'L2', truncate: 'L3', generate: 'L5' }

const FIELD_LABEL = {
  dim: '向量维度', model: '模型', top_k: '候选数', fused: '融合后', dense: '语义路',
  chunk_ids: '命中切片', scores: '得分', chunk_id: '切片', score: '得分', doc_id: '文档',
  reason: '原因', skipped: '跳过', citations: '引用', degraded: '降级', backend: '后端',
  token_budget: '上下文预算', answer_chars: '答案字数', prompt_tokens: '输入 tokens',
  completion_tokens: '输出 tokens', sampled: '采样密度', terms: '检索词', candidates: '候选',
}

function brief(key, v) {
  if (key === 'chunk_ids') return `${v.length} 个切片`
  if (key === 'scores') return ''
  if (key === 'citations') return Array.isArray(v) ? `${v.length} 条` : ''
  if (key === 'model') return String(v)
  if (typeof v === 'boolean') return v ? '是' : '否'
  return String(v)
}

function FunnelStage({ meta, ev }) {
  const [open, setOpen] = useState(false)
  const entries = Object.entries(ev || {}).filter(([k]) => k !== 'note')
  const pairs = entries.filter(([k, v]) => v != null && !(Array.isArray(v) && v.length === 0))
  return (
    <div className="fstage">
      <button className="fstage-head" onClick={() => setOpen(o => !o)}>
        <span className="fstage-no">{STAGE_NO[meta.key] || ''}</span>
        <span className="fstage-name">{meta.label}</span>
        <span className="fstage-brief">{meta.brief(ev)}</span>
        <span className="fstage-arrow">{open ? '▾' : '▸'}</span>
      </button>
      {open && <div className="fstage-body">
        {meta.render ? meta.render(ev) : pairs.map(([k, v]) => (
          <div key={k} className="frow">
            <span className="frow-k">{FIELD_LABEL[k] || k}</span>
            <span className="frow-v">{brief(k, v) || '—'}</span>
          </div>
        ))}
        {ev?.note && <div className="fnote">{ev.note}</div>}
      </div>}
    </div>
  )
}

const LAYER_META = [
  { key: 'query_rewrite', label: '多轮改写(会话)', brief: e => e.degraded ? '改写失败，已用原问题检索' : `历史 ${e.turns_used} 条 → 自包含问题`,
    render: e => <div>
      <div className="frow"><span className="frow-k">原始问题</span><span className="frow-v">{e.original}</span></div>
      <div className="frow"><span className="frow-k">改写后</span><span className="frow-v">{e.rewritten}</span></div>
    </div> },
  { key: 'embed', label: '问题向量化', brief: e => `${e.model} · ${e.dim} 维` },
  { key: 'recall_dense', label: 'L1 语义召回', brief: e => `${(e.chunk_ids || []).length} 个候选`,
    render: e => <ChunkList ids={e.chunk_ids} scores={e.scores} /> },
  { key: 'recall_sparse', label: 'L1 关键词召回(BM25)', brief: e => `${(e.chunk_ids || []).length} 个候选`,
    render: e => <ChunkList ids={e.chunk_ids} scores={e.scores} /> },
  { key: 'fuse_rrf', label: 'L1 双路融合(RRF)', brief: e => `语义 ${e.dense || 0} + 关键词 ${e.sparse || 0} → ${e.fused || 0}` },
  { key: 'rerank', label: 'L2 重排', brief: e => e.skipped ? '未接入(排队升级项)' : '完成' },
  { key: 'truncate', label: 'L3 上下文截断', brief: e => `${(e.chunk_ids || []).length} 片入选 · 预算 ${e.token_budget} tok` },
  { key: 'generate', label: 'L5 生成', brief: e => `${e.model}${e.degraded ? ' · 已降级' : ''} · ${e.citations?.length || 0} 条引用`,
    render: e => <div className="frow"><span className="frow-k">引用切片</span>
      <span className="frow-v">{(e.citations || []).join('、') || '—'}</span></div> },
]

function ChunkList({ ids, scores }) {
  if (!ids?.length) return <div className="fnote">无候选——切片粒度/查询词/权限可能导致未命中</div>
  const n = Math.min(3, ids.length)
  return <div>
    {ids.slice(0, n).map((id, i) => <div key={id + i} className="frow">
      <span className="frow-k">#{i + 1}</span>
      <span className="frow-v"><code>{String(id).slice(0, 12)}</code>
        {scores?.[i] != null && ` · 分数 ${Number(scores[i]).toFixed(4)}`}</span>
    </div>)}
    {ids.length > n && <div className="fnote">其余 {ids.length - n} 个候选略</div>}
  </div>
}


export default function Chat() {
  const [messages, setMessages] = useState([])
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [cites, setCites] = useState([])
  const [trace, setTrace] = useState(null)
  const [panel, setPanel] = useState('cites')  // cites | trace | search
  const [searchHits, setSearchHits] = useState([])
  const [sessionId, setSessionId] = useState(() =>
    's-' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8))
  const [voted, setVoted] = useState({})        // trace_id -> label，防重复反馈
  const [replayView, setReplayView] = useState(null)  // {trace_id, stages} 归因回放展示的 trace
  const [commentFor, setCommentFor] = useState(null)  // 正在填写点踩原因的 trace_id
  const [commentText, setCommentText] = useState('')
  const [sessions, setSessions] = useState([])   // 历史会话列表（当前页）
  const [showSessions, setShowSessions] = useState(false)
  const [sessQ, setSessQ] = useState('')        // 会话搜索词（输入即时，请求防抖）
  const [sessPage, setSessPage] = useState(1)
  const [sessPageSize, setSessPageSize] = useState(10)
  const [sessTotal, setSessTotal] = useState(0)
  const [sessLoading, setSessLoading] = useState(false)

  const fmtTime = ts => ts ? new Date(ts).toLocaleTimeString('zh-CN', { hour12: false }) : ''
  const fmtDay = ts => ts ? new Date(ts).toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' }) : ''
  // 会话列表用相对时间：今天显示时刻，昨天标注，更早显示日期（生产 IM 通用习惯）
  const relTime = ts => {
    if (!ts) return ''
    const d = new Date(ts), now = new Date()
    const sameDay = d.toDateString() === now.toDateString()
    const yest = new Date(now); yest.setDate(now.getDate() - 1)
    if (sameDay) return fmtTime(ts)
    if (d.toDateString() === yest.toDateString()) return '昨天 ' + fmtTime(ts)
    return fmtDay(ts) + ' ' + fmtTime(ts)
  }

  async function loadSessions(q, page, pageSize) {
    setSessLoading(true)
    try {
      const r = await listSessions(q ?? sessQ, page ?? sessPage, pageSize ?? sessPageSize)
      setSessions(r.sessions || [])
      setSessTotal(r.total || 0)
      if (r.page) setSessPage(r.page)
    } catch (e) { toast('加载会话列表失败：' + e.message, 'error') }
    finally { setSessLoading(false) }
  }

  async function openSessions() {
    if (showSessions) { setShowSessions(false); return }
    setShowSessions(true)
    setSessQ(''); setSessPage(1)
    await loadSessions('', 1)
  }

  // 搜索防抖：输入停 350ms 才请求，重置回第 1 页
  const sessQTimer = React.useRef(null)
  function onSessQChange(v) {
    setSessQ(v)
    clearTimeout(sessQTimer.current)
    sessQTimer.current = setTimeout(() => loadSessions(v, 1), 350)
  }
  const sessPages = Math.max(1, Math.ceil(sessTotal / 10))

  async function resumeSession(sid) {
    try {
      const r = await getSessionMessages(sid)
      const msgs = []
      for (const m of r.messages || []) {
        if (m.query) msgs.push({ role: 'user', text: m.query, ts: m.ts })
        if (m.answer) msgs.push({ role: 'assistant', text: m.answer, ts: m.ts, data: {
          trace_id: m.trace_id, answer: m.answer,
          citations: [],   // 恢复的历史消息引用面板置空（引用快照在 trace 里，可点归因回放看）
          cost: { total_tokens: (m.cost || {}).total_tokens || 0, estimated_cost_cny: (m.cost || {}).estimated_cost_cny || 0, model: (m.cost || {}).model || '' },
          latency_ms: { total: (m.latency_ms || {}).total || 0 },
          voted: m.feedback,
        } })
      }
      setMessages(msgs)
      setSessionId(sid)
      setTrace(null); setCites([]); setSearchHits([]); setReplayView(null)
      setVoted(Object.fromEntries((r.messages || []).filter(m => m.feedback)
        .map(m => [m.trace_id, m.feedback])))
      setShowSessions(false)
      setSessPage(1); setSessQ(''); setSessTotal(0)
      loadSessions('', 1)   // 当前会话徽标要跟着切到恢复的会话，刷新当前页
    } catch (e) { toast('恢复会话失败：' + e.message, 'error') }
  }

  function newSession() {
    setMessages([]); setTrace(null); setCites([]); setSearchHits([])
    setReplayView(null); setVoted({}); setCommentFor(null); setCommentText('')
    setSessionId('s-' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8))
  }

  async function send() {
    const q = query.trim()
    if (!q || busy) return
    setQuery(''); setBusy(true)
    setMessages(m => [...m, { role: 'user', text: q, ts: new Date().toISOString() }])
    try {
      const d = await chat(q, null, sessionId)
      setMessages(m => [...m, { role: 'assistant', text: d.answer, ts: new Date().toISOString(), data: d }])
      setCites(d.citations || [])
      setTrace(d)
      setSearchHits([])   // 新一轮提问：清空上一轮的检索结果，点检索标签时按新问题重查
      setPanel('cites')
    } catch (e) {
      setMessages(m => [...m, { role: 'assistant', text: `错误：${e.message}`, error: true }])
    } finally { setBusy(false) }
  }

  async function vote(traceId, label, comment = '') {
    if (!traceId) return
    // 防重复：同一 trace 只记一次标签；带 comment 的补充说明不受限
    if (voted[traceId] && !comment) {
      if (commentFor === traceId) { setCommentFor(null); setCommentText('') }
      return
    }
    try {
      await sendFeedback(traceId, label, comment)
      setVoted(m => ({ ...m, [traceId]: label }))
      if (commentFor === traceId) { setCommentFor(null); setCommentText('') }
      toast(comment ? '已记录纠错说明，感谢！'
        : (label === 'good' ? '已记录反馈，感谢！' : '已记录，将进入 bad case 池用于改进'))
    } catch (e) { toast('反馈失败：' + e.message, 'error') }
  }

  async function replay(traceId) {
    // 修复：回放原来只认最新 trace——多轮对话里点历史消息的回放会拉错记录。
    // 回放结果存 replayView（带 trace_id），归因面板优先展示它，历史/最新都不会错位。
    if (!traceId) return
    try {
      const r = await getTrace(traceId)
      setReplayView({ trace_id: traceId, stages: r.stages || {} })
      setPanel('trace')
    } catch (e) { toast('回放失败：' + e.message, 'error') }
  }

  async function trySearch() {
    // 查询词优先级：输入框 > 最后一条「用户」提问。
    // 修复：原逻辑取 messages 最后一条——提问后那是 assistant 的整段回答，
    // 几百字的回答文本当查询词发给 /search，检索结果完全发散。
    const lastUserMsg = [...messages].reverse().find(m => m.role === 'user')
    const q = query.trim() || (lastUserMsg ? lastUserMsg.text : '')
    if (!q) return
    setSearchHits([])   // 先清空再请求，避免残留旧结果
    try {
      const r = await search(q, 10, [])
      setSearchHits(r.chunks || [])
      setPanel('search')
      if (!r.chunks?.length) {
        setSearchHits([{ chunk_id: '_none', source_doc: '（无命中）', score: 0,
          page: 0, text: `检索已执行（查询词：${q}），但未找到相关的可见文档。可能原因：权限部门不匹配 / 关键词不在文档中。` }])
      }
    } catch (e) {
      setSearchHits([{ chunk_id: '_err', source_doc: '（检索失败）', score: 0,
        page: 0, text: `检索请求失败：${e.message}。若服务刚重启，稍候 2 秒重试。` }])
      setPanel('search')
    }
  }

  function openSearch() {
    // 点「检索」标签：从未检索过时自动用当前问题检索一次。
    // 无命中/失败场景会填占位条目，所以空数组 = 还没检索过。
    setPanel('search')
    if (searchHits.length === 0) trySearch()
  }
  return (
    <div className="page chat-page">
      <div className="chat-col">
        <div className="page-head"><h2>智能问答</h2>
          <span className="sub">带引用生成 · 全链路 trace · 单次成本</span>
          <span className="head-actions">
            <button className="ghost" onClick={openSessions}>
              {showSessions ? '收起历史' : '历史会话'}</button>
            <button className="primary" onClick={newSession}>＋ 新会话</button>
          </span></div>
        {showSessions && <div className="card session-list">
          <div className="session-head">
            <h3>历史会话</h3><span className="count">{sessTotal}</span>
            <input className="inp session-search" value={sessQ}
              onChange={e => onSessQChange(e.target.value)}
              placeholder="搜索会话内容…" />
            {sessQ && <button className="link" onClick={() => onSessQChange('')}>清空</button>}
            <button className="link close" onClick={() => setShowSessions(false)}>收起</button>
          </div>
          <div className="session-scroll">
            {sessLoading ? <p className="hint">加载中…</p> :
             sessions.length === 0 ? <p className="hint">{sessQ ? '没有匹配的会话。' : '暂无历史会话，发起提问后自动保存。'}</p> :
              <table className="tbl">
                <thead><tr><th>会话</th><th>轮次</th><th>最后活跃</th><th></th></tr></thead>
                <tbody>{sessions.map(s0 => <tr key={s0.session_id}
                    className={s0.session_id === sessionId ? 'current' : ''}>
                  <td className="s-title">
                    {s0.session_id === sessionId && <span className="badge-current">当前</span>}
                    {s0.title}</td>
                  <td>{Math.floor(s0.msgs / 2)}</td>
                  <td>{relTime(s0.last_active)}</td>
                  <td>{s0.session_id === sessionId
                    ? <span className="hint">进行中</span>
                    : <button className="link" onClick={() => resumeSession(s0.session_id)}>恢复</button>}</td>
                </tr>)}</tbody>
              </table>}
          </div>
          {sessTotal > 0 && <div className="session-pager">
            <span className="hint">共 {sessTotal} 条</span>
            <span className="pager-size">
              每页
              <select className="pager-select" value={sessPageSize} disabled={sessLoading}
                onChange={e => { setSessPageSize(Number(e.target.value)); setSessPage(1); loadSessions(sessQ, 1, Number(e.target.value)) }}>
                {[10, 20, 50, 100].map(n => <option key={n} value={n}>{n}</option>)}
              </select>
              条
            </span>
            <button className="ghost" disabled={sessPage <= 1 || sessLoading}
              onClick={() => loadSessions(sessQ, sessPage - 1, sessPageSize)}>‹ 上一页</button>
            <span className="hint">第 {sessPage} / {Math.max(1, Math.ceil(sessTotal / sessPageSize))} 页</span>
            <button className="ghost" disabled={sessPage >= Math.ceil(sessTotal / sessPageSize) || sessLoading}
              onClick={() => loadSessions(sessQ, sessPage + 1, sessPageSize)}>下一页 ›</button>
          </div>}
        </div>}
        <div className="msgs">
          {messages.length === 0 && <div className="empty">
            <h3>从企业文档中找答案</h3>
            <p>先在「知识库」上传文档，再回来提问。回答会附带引用溯源。</p>
            <p className="hint">双路召回（语义+关键词）· 带引用生成 · 全链路 trace</p>
          </div>}
          {messages.map((m, i) => (
            <div key={i} className={`msg ${m.role} ${m.error ? 'err' : ''}`}>
              <div className="who">
                {m.role === 'user' ? '我' : '助手'}
                {m.ts && <span className="msg-ts">{fmtDay(m.ts)} {fmtTime(m.ts)}</span>}
              </div>
              <div className="bubble">{m.text}</div>
              {m.data?.citations?.some(c => c.image_id) &&
                <div className="bubble-imgs" style={bubbleImgsStyle}>
                  {m.data.citations.filter(c => c.image_id).map(c =>
                    <img key={c.chunk_id}
                      src={`/api/images/${c.doc_id}/${c.image_id}.png?token=${getToken()}`}
                      alt={c.image_id} title={`${c.marker} ${c.source_doc} — 点击放大`}
                      style={{ maxHeight: 180, maxWidth: '32%', objectFit: 'contain',
                               borderRadius: 8, border: '1px solid var(--line)',
                               cursor: 'zoom-in' }}
                      onClick={e => {
                        const el = e.target
                        el.style.maxHeight = el.style.maxHeight === 'none' ? 180 : 'none'
                        el.style.maxWidth = el.style.maxWidth === 'none' ? '32%' : 'none'
                        el.style.cursor = el.style.cursor === 'zoom-out' ? 'zoom-in' : 'zoom-out'
                      }} />)}
                  <div className="hint" style={{ width: '100%' }}>
                    🖼 以上为回答依据的原文图片(引用面板可看描述详情;点击图片放大)
                  </div>
                </div>}
              {m.data && <div className="msg-actions">
                <button onClick={() => vote(m.data.trace_id, 'good')}
                  disabled={voted[m.data.trace_id] === 'good'}>
                  {voted[m.data.trace_id] === 'good' ? '✓ 已赞' : '👍 有帮助'}</button>
                <button onClick={() => { vote(m.data.trace_id, 'bad'); setCommentFor(m.data.trace_id); setCommentText('') }}
                  disabled={voted[m.data.trace_id] === 'bad'}>
                  {voted[m.data.trace_id] === 'bad' ? '✓ 已点踩' : '👎 答得不对'}</button>
                <button onClick={() => replay(m.data.trace_id)}>🔍 归因回放</button>
                <span className="meta-inline">trace {m.data.trace_id} · {m.data.cost.total_tokens} tokens
                  · ¥{m.data.cost.estimated_cost_cny} · {(m.data.latency_ms.total / 1000).toFixed(2)}s</span>
                {m.data.voted &&
                  <span className="meta-inline">{m.data.voted === 'good' ? '✓ 已评价：有帮助' : '✓ 已评价：答得不对'}</span>}
                {commentFor === m.data.trace_id &&
                  <span style={{ display: 'flex', gap: 6, width: '100%' }}>
                    <input className="inp" style={{ flex: 1 }} value={commentText}
                      onChange={e => setCommentText(e.target.value)}
                      onKeyDown={e => e.key === 'Enter' && vote(m.data.trace_id, 'bad', commentText.trim())}
                      placeholder="一句话说明哪里不对（可选，Enter 提交）" autoFocus />
                    <button className="ghost" onClick={() => vote(m.data.trace_id, 'bad', commentText.trim())}>提交</button>
                    <button className="ghost" onClick={() => { setCommentFor(null); setCommentText('') }}>跳过</button>
                  </span>}
              </div>}
            </div>
          ))}
        </div>
        <div className="composer">
          <textarea value={query} onChange={e => setQuery(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() } }}
            placeholder="输入问题，Enter 发送（Shift+Enter 换行）" rows={2} />
          <div className="composer-btns">
            <button className="ghost" onClick={trySearch}>仅检索（不生成答案）</button>
            <button onClick={send} disabled={busy || !query.trim()}>{busy ? '…' : '发送'}</button>
          </div>
        </div>
      </div>

      <aside className="side-panel">
        <div className="tabs">
          <button className={panel === 'cites' ? 'on' : ''} onClick={() => setPanel('cites')}>引用 {cites.length}</button>
          <button className={panel === 'trace' ? 'on' : ''} onClick={() => setPanel('trace')}>归因</button>
          <button className={panel === 'search' ? 'on' : ''} onClick={openSearch}>检索 {searchHits.length}</button>
        </div>
        {panel === 'cites' && <div className="panel-body">
          {cites.length === 0 ? <p className="hint">回答后显示命中的原文快照、页码与引用标记。</p> :
            cites.map(c => <div className="cite" key={c.chunk_id}>
              <div className="cite-mark">{c.marker} · {c.source_doc} p{c.page} · {c.section || '—'}</div>
              {c.image_id && <>
                <img src={`/api/images/${c.doc_id}/${c.image_id}.png?token=${getToken()}`}
                  alt={c.image_id}
                  style={{ maxWidth: '100%', maxHeight: 260, borderRadius: 8,
                           border: '1px solid var(--line)', margin: '6px 0', cursor: 'zoom-in' }}
                  onClick={e => {
                    const el = e.target
                    el.style.maxHeight = el.style.maxHeight === 'none' ? 260 : 'none'
                    el.style.cursor = el.style.cursor === 'zoom-out' ? 'zoom-in' : 'zoom-out'
                  }} />
                <div className="hint">🖼 上图为此条引用对应的原文图片(点击放大/还原)</div>
              </>}
              <div className="cite-text">{c.text}</div>
              <div className="cite-id">{c.chunk_id}</div>
            </div>)}
        </div>}
        {panel === 'trace' && <div className="panel-body">
          {!trace && !replayView ? <p className="hint">暂无问答记录。</p> : <>
            <div className="kv"><b>trace_id</b><code>{replayView?.trace_id || trace?.trace_id}</code></div>
            {trace && !replayView && <>
              <div className="kv"><b>阶段耗时</b>
                {Object.entries(trace.latency_ms || {}).map(([k, v]) => <div key={k}>{k} <span>{v}ms</span></div>)}
              </div>
              <div className="kv"><b>成本</b><div>{trace.cost.total_tokens} tokens · ¥{trace.cost.estimated_cost_cny} · {trace.cost.model}</div></div>
            </>}
            {replayView && <div className="kv"><b>五层归因证据{replayView.trace_id !== trace?.trace_id ? '（历史消息回放）' : ''}</b>
              <div className="funnel">
                {LAYER_META.map(meta => {
                  const ev = replayView.stages?.[meta.key]
                  if (!ev) return null
                  return <FunnelStage key={meta.key} meta={meta} ev={ev} />
                })}
              </div>
            </div>}
            {!replayView && <button className="ghost wide" onClick={() => trace && replay(trace.trace_id)}>加载完整 trace 证据</button>}
          </>}
        </div>}
        {panel === 'search' && <div className="panel-body">
          <p className="hint">检索预览：对当前问题独立跑一次原始检索（命中切片 + 相关度得分，不经过 LLM）。回答实际使用的原文在「引用」页——两处参数不同，结果可能有差异。可用于检查召回质量与权限可见性。</p>
          {searchHits.map(h => <div className="cite" key={h.chunk_id}>
            <div className="cite-mark">{h.source_doc} p{h.page} · score {h.score}</div>
            <div className="cite-text">{h.text}</div>
          </div>)}
        </div>}
      </aside>
    </div>
  )
}
