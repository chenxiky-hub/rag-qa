import React, { useEffect, useState } from 'react'
import { listDocs, upload, search } from '../api.js'

export default function Knowledge({ dept }) {
  const [docs, setDocs] = useState([])
  const [busy, setBusy] = useState(false)
  const [deptInput, setDeptInput] = useState(dept || 'dept_tech')
  const [probe, setProbe] = useState('')
  const [chunks, setChunks] = useState([])
  const [msg, setMsg] = useState('')

  async function load() {
    try { setDocs(await listDocs()) } catch (e) { setMsg('加载失败：' + e.message) }
  }
  useEffect(() => { load(); setDeptInput(dept || 'dept_tech') }, [dept])

  async function onUpload(e) {
    const file = e.target.files?.[0]
    if (!file) return
    setBusy(true); setMsg('')
    try {
      const d = deptInput.split(',').map(s => s.trim()).filter(Boolean)
      const r = await upload(file, d)
      setMsg(`入库成功：${r.chunk_count} 个切片，版本 v${r.version}，doc_id ${r.doc_id}`)
      await load()
    } catch (err) { setMsg('上传失败：' + err.message) }
    finally { setBusy(false); e.target.value = '' }
  }

  async function probeChunks() {
    if (!probe.trim()) return
    try {
      const r = await search(probe.trim(), 20, [])
      setChunks(r.chunks || [])
      setMsg(`命中 ${r.chunks.length} 个切片（按当前部门权限过滤）`)
    } catch (e) { setMsg('检索失败：' + e.message) }
  }

  return (
    <div className="page">
      <div className="page-head"><h2>知识库</h2>
        <span className="sub">文档上传 · 版本管理 · 切片检查</span></div>
      {msg && <div className="banner">{msg}</div>}
      <div className="grid2">
        <section className="card">
          <h3>上传文档</h3>
          <label className="lbl">可见部门（逗号分隔，多部门用数组）</label>
          <input className="inp" value={deptInput} onChange={e => setDeptInput(e.target.value)} />
          <label className="file-btn">
            {busy ? '处理中…' : '选择 PDF / TXT / MD'}
            <input type="file" accept=".pdf,.txt,.md" onChange={onUpload} disabled={busy} />
          </label>
          <p className="hint">同文件名重复上传会产生新版本，检索只认 current_version；
            旧版归档可回滚。切片在召回阶段按部门过滤，不会在生成后过滤。</p>
        </section>
        <section className="card">
          <h3>切片检查</h3>
          <label className="lbl">输入关键词，查看当前可见的切片</label>
          <div className="row">
            <input className="inp" value={probe} onChange={e => setProbe(e.target.value)}
              placeholder="例如：报销" />
            <button onClick={probeChunks}>检索</button>
          </div>
          <div className="chunk-list">
            {chunks.length === 0 ? <p className="hint">无结果</p> : chunks.map(c =>
              <div className="chunk" key={c.chunk_id}>
                <div className="cite-mark">{c.source_doc} p{c.page} · score {c.score}</div>
                <div className="cite-text">{c.text}</div>
              </div>)}
          </div>
        </section>
      </div>
      <section className="card">
        <h3>文档列表 <span className="count">{docs.length}</span></h3>
        <table className="tbl">
          <thead><tr><th>文档</th><th>当前版本</th><th>状态</th><th>可见部门</th><th>doc_id</th></tr></thead>
          <tbody>{docs.length === 0 ? <tr><td colSpan="5" className="hint">暂无文档</td></tr> :
            docs.map(d => <tr key={d.doc_id}>
              <td><b>{d.title}</b></td><td>v{d.current_version}</td>
              <td><span className={d.status === 'active' ? 'ok' : ''}>{d.status}</span></td>
              <td>{d.dept.join(', ') || '公共'}</td><td><code>{d.doc_id}</code></td>
            </tr>)}
          </tbody>
        </table>
      </section>
    </div>
  )
}
