import React, { useState } from 'react'
import { chat, getTrace, sendFeedback, search } from '../api.js'

export default function Chat() {
  const [messages, setMessages] = useState([])
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [cites, setCites] = useState([])
  const [trace, setTrace] = useState(null)
  const [panel, setPanel] = useState('cites')  // cites | trace | search
  const [searchHits, setSearchHits] = useState([])

  async function send() {
    const q = query.trim()
    if (!q || busy) return
    setQuery(''); setBusy(true)
    setMessages(m => [...m, { role: 'user', text: q }])
    try {
      const d = await chat(q)
      setMessages(m => [...m, { role: 'assistant', text: d.answer, data: d }])
      setCites(d.citations || [])
      setTrace(d)
      setPanel('cites')
    } catch (e) {
      setMessages(m => [...m, { role: 'assistant', text: `错误：${e.message}`, error: true }])
    } finally { setBusy(false) }
  }

  async function vote(label) {
    if (!trace) return
    try { await sendFeedback(trace.trace_id, label); alert('已记录，将进入 bad case 池') }
    catch (e) { alert('反馈失败：' + e.message) }
  }

  async function replay() {
    if (!trace) return
    try {
      const r = await getTrace(trace.trace_id)
      setPanel('trace'); setTrace({ ...trace, replay: r })
    } catch (e) { alert('回放失败：' + e.message) }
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

  return (
    <div className="page chat-page">
      <div className="chat-col">
        <div className="page-head"><h2>智能问答</h2>
          <span className="sub">带引用生成 · 全链路 trace · 单次成本</span></div>
        <div className="msgs">
          {messages.length === 0 && <div className="empty">
            <h3>从企业文档中找答案</h3>
            <p>先在「知识库」上传文档，再回来提问。回答会附带引用溯源。</p>
            <p className="hint">双路召回（语义+关键词）· 带引用生成 · 全链路 trace</p>
          </div>}
          {messages.map((m, i) => (
            <div key={i} className={`msg ${m.role} ${m.error ? 'err' : ''}`}>
              <div className="who">{m.role === 'user' ? '我' : '助手'}</div>
              <div className="bubble">{m.text}</div>
              {m.data && <div className="msg-actions">
                <button onClick={() => vote('good')}>👍 有帮助</button>
                <button onClick={() => vote('bad')}>👎 答得不对</button>
                <button onClick={replay}>🔍 归因回放</button>
                <span className="meta-inline">trace {m.data.trace_id} · {m.data.cost.total_tokens} tokens
                  · ¥{m.data.cost.estimated_cost_cny} · {(m.data.latency_ms.total / 1000).toFixed(2)}s</span>
              </div>}
            </div>
          ))}
        </div>
        <div className="composer">
          <textarea value={query} onChange={e => setQuery(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() } }}
            placeholder="输入问题，Enter 发送（Shift+Enter 换行）" rows={2} />
          <div className="composer-btns">
            <button className="ghost" onClick={trySearch}>仅检索（给中台）</button>
            <button onClick={send} disabled={busy || !query.trim()}>{busy ? '…' : '发送'}</button>
          </div>
        </div>
      </div>

      <aside className="side-panel">
        <div className="tabs">
          <button className={panel === 'cites' ? 'on' : ''} onClick={() => setPanel('cites')}>引用 {cites.length}</button>
          <button className={panel === 'trace' ? 'on' : ''} onClick={() => setPanel('trace')}>归因</button>
          <button className={panel === 'search' ? 'on' : ''} onClick={() => setPanel('search')}>检索 {searchHits.length}</button>
        </div>
        {panel === 'cites' && <div className="panel-body">
          {cites.length === 0 ? <p className="hint">回答后显示命中的原文快照、页码与引用标记。</p> :
            cites.map(c => <div className="cite" key={c.chunk_id}>
              <div className="cite-mark">{c.marker} · {c.source_doc} p{c.page} · {c.section || '—'}</div>
              <div className="cite-text">{c.text}</div>
              <div className="cite-id">{c.chunk_id}</div>
            </div>)}
        </div>}
        {panel === 'trace' && <div className="panel-body">
          {!trace ? <p className="hint">暂无问答记录。</p> : <>
            <div className="kv"><b>trace_id</b><code>{trace.trace_id}</code></div>
            <div className="kv"><b>阶段耗时</b>
              {Object.entries(trace.latency_ms || {}).map(([k, v]) => <div key={k}>{k} <span>{v}ms</span></div>)}
            </div>
            <div className="kv"><b>成本</b><div>{trace.cost.total_tokens} tokens · ¥{trace.cost.estimated_cost_cny} · {trace.cost.model}</div></div>
            {trace.replay && <div className="kv"><b>五层归因证据</b>
              {Object.entries(trace.replay.stages || {}).map(([k, v]) =>
                <div key={k} className="stage">{k}<pre>{JSON.stringify(v, null, 1)}</pre></div>)}
            </div>}
            {!trace.replay && <button className="ghost wide" onClick={replay}>加载完整 trace 证据</button>}
          </>}
        </div>}
        {panel === 'search' && <div className="panel-body">
          <p className="hint">「仅检索」返回候选 chunk + 引用，不生成答案（供中台 Agent 消费）。</p>
          {searchHits.map(h => <div className="cite" key={h.chunk_id}>
            <div className="cite-mark">{h.source_doc} p{h.page} · score {h.score}</div>
            <div className="cite-text">{h.text}</div>
          </div>)}
        </div>}
      </aside>
    </div>
  )
}
