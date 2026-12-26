import React, { useEffect, useState } from 'react'
import { getMetrics, getBadCases, getTrace, chat } from '../api.js'

const LAYERS = [
  ['L1 召回', 'recall_dense', 'gold chunk 是否在候选里 → 否：切片/embedding/混合召回'],
  ['L2 重排', 'rerank', '候选被排到 Top-K 之外 → 否：接 Rerank'],
  ['L3 截断', 'truncate', '被 token budget 截掉 → 否：调 budget 或父 chunk 回退'],
  ['L4 上下文位置', 'context_position', '命中但在长上下文中被忽略 → 否：重排位置'],
  ['L5 生成', 'generate', '证据齐全仍答错 → 否：prompt / 模型 / 拒答策略']
]

export default function Eval() {
  const [metrics, setMetrics] = useState(null)
  const [bad, setBad] = useState([])
  const [selected, setSelected] = useState(null)
  const [query, setQuery] = useState('')
  const [run, setRun] = useState(null)
  const [replaying, setReplaying] = useState(false)

  async function load() {
    try {
      setMetrics(await getMetrics())
      setBad(await getBadCases())
    } catch (e) { console.error(e) }
  }
  useEffect(() => { load() }, [])

  async function openCase(c) {
    try { setSelected({ ...c, trace: await getTrace(c.trace_id) }) }
    catch (e) { setSelected({ ...c, error: e.message }) }
  }

  async function replayQuery() {
    if (!query.trim() || replaying) return
    setReplaying(true); setRun(null)
    try {
      const r = await chat(query.trim())
      let trace = null
      try { trace = await getTrace(r.trace_id) } catch (e) { /* trace 拉取失败不阻塞摘要展示 */ }
      setRun({ ...r, trace })
      load()   // 刷新 P50/P99 聚合(刚跑的这题已计入)
    } catch (e) {
      setRun({ error: e.message })
    } finally {
      setReplaying(false)
    }
  }

  return (
    <div className="page">
      <div className="page-head"><h2>评测与归因</h2>
        <span className="sub">可观测回答「这一次为什么错」，可评测回答「整体是否变好」</span></div>

      <div className="kpis">
        <div className="kpi"><b>{metrics?.total ?? '—'}</b><span>累计问答</span></div>
        <div className="kpi"><b>{metrics?.bad_cases ?? '—'}</b><span>点踩 / bad case</span></div>
        <div className="kpi"><b>{metrics?.total_tokens ?? '—'}</b><span>累计 tokens</span></div>
        <div className="kpi"><b>{metrics ? (metrics.total ? (100 * metrics.bad_cases / metrics.total).toFixed(1) : 0) + '%' : '—'}</b><span>点踩率</span></div>
      </div>

      <div className="grid2">
        <section className="card">
          <h3>五层归因漏斗</h3>
          <p className="hint">答错时从上到下逐层排除，每层都要有 trace 证据（方案 5.3）。</p>
          <ol className="funnel">{LAYERS.map(([name, key, desc]) =>
            <li key={key}><b>{name}</b><span>{desc}</span></li>)}</ol>
        </section>
        <section className="card">
          <h3>阶段耗时 P50 / P99</h3>
          <table className="tbl">
            <thead><tr><th>阶段</th><th>P50</th><th>P99</th><th>样本</th></tr></thead>
            <tbody>{metrics?.stages_ms && Object.entries(metrics.stages_ms).map(([k, v]) =>
              <tr key={k}><td>{k}</td><td>{v.p50}ms</td><td>{v.p99}ms</td><td>{v.samples}</td></tr>
            )}</tbody>
          </table>
          <div className="row" style={{ marginTop: 12 }}>
            <input className="inp" value={query} onChange={e => setQuery(e.target.value)}
              placeholder="跑一题看归因" onKeyDown={e => e.key === 'Enter' && replayQuery()} />
            <button onClick={replayQuery} disabled={replaying}>{replaying ? '执行中…' : '执行'}</button>
          </div>
          {run?.error && <pre className="json">{JSON.stringify({ error: run.error }, null, 1)}</pre>}
          {run && !run.error && <>
            <div className="kpis" style={{ marginTop: 12 }}>
              <div className="kpi"><b>{(run.latency_ms?.total / 1000).toFixed(2)}s</b><span>端到端</span></div>
              <div className="kpi"><b>{run.cost?.total_tokens}</b><span>tokens</span></div>
              <div className="kpi"><b>¥{run.cost?.estimated_cost_cny}</b><span>本次成本</span></div>
              <div className="kpi"><b>{run.citations?.length ?? 0}</b><span>引用 chunk</span></div>
            </div>
            <p style={{ margin: '10px 0 4px' }}><b>回答：</b>{run.answer}</p>
            {run.citations?.length > 0 && <p className="hint">引用:{run.citations.map(c =>
              `[${c.marker}] ${c.source_doc || c.doc_id?.slice(0, 8)} p${c.page}`).join('　')}</p>}
            {run.trace && <>
              <table className="tbl" style={{ marginTop: 10 }}>
                <thead><tr><th>阶段</th><th>耗时</th><th>证据摘要</th></tr></thead>
                <tbody>{['embed', 'recall_dense', 'recall_sparse', 'fuse_rrf', 'rerank',
                  'truncate', 'generate'].map(k => {
                  const st = run.trace.stages?.[k]
                  if (!st) return null
                  const ev = {
                    embed: () => `${st.dim} 维 · ${st.model}`,
                    recall_dense: () => `dense Top${st.top_k}: ${(st.dense_only || []).slice(0, 3).join(', ')}${(st.dense_only || []).length > 3 ? ' …' : ''}`,
                    recall_sparse: () => `BM25 命中 ${(st.chunk_ids || []).length} 条`,
                    fuse_rrf: () => `融合后 ${st.fused} 条(dense ${st.dense}/sparse ${st.sparse})`,
                    rerank: () => st.skipped ? `跳过:${st.reason}` : `重排 ${(st.chunk_ids || []).length} 条`,
                    truncate: () => `送入 ${st.chunk_ids?.length} 条 · budget ${st.token_budget}`,
                    generate: () => `${st.model}${st.degraded ? ' · 已降级' : ''} · 引用 ${(st.citations || []).length} 条`,
                  }[k]
                  return <tr key={k}>
                    <td>{k}</td><td>{(run.latency_ms?.[k] ?? 0).toFixed(1)}ms</td>
                    <td>{ev ? ev() : JSON.stringify(st).slice(0, 80)}</td>
                  </tr>
                })}</tbody>
              </table>
              <details style={{ marginTop: 8 }}>
                <summary className="hint" style={{ cursor: 'pointer' }}>完整 trace 原始数据({run.trace_id})</summary>
                <pre className="json">{JSON.stringify(run.trace.stages, null, 1)}</pre>
              </details>
            </>}
          </>}
        </section>
      </div>

      <section className="card">
        <h3>Bad case 池 <span className="count">{bad.length}</span></h3>
        <p className="hint">用户点踩自动回流；人工确认后进评测集，驱动定向改动，上线后再用观测验证——同一个循环的两个齿轮。</p>
        {bad.length === 0 ? <p className="hint">暂无 bad case。</p> :
          <table className="tbl">
            <thead><tr><th>时间</th><th>问题</th><th>用户</th><th>标签</th><th>说明</th><th>操作</th></tr></thead>
            <tbody>{bad.map(c => <tr key={c.trace_id}>
              <td>{c.ts?.slice(0, 19)}</td><td>{c.query}</td><td>{c.user_id}</td>
              <td>{c.feedback}</td>
              <td>{c.comment || '—'}</td>
              <td><button className="link" onClick={() => openCase(c)}>查看证据</button></td>
            </tr>)}</tbody>
          </table>}
        {selected && <div className="evidence">
          <div className="row"><h4>归因证据 · {selected.trace_id}</h4>
            <button className="link" onClick={() => setSelected(null)}>关闭</button></div>
          <p><b>问题：</b>{selected.query}</p><p><b>回答：</b>{selected.answer}</p>
          <pre className="json">{JSON.stringify(selected.trace?.stages || selected.stages || selected.error, null, 1)}</pre>
        </div>}
      </section>
    </div>
  )
}
