import React, { useEffect, useState } from 'react'
import { listDocs, upload, search, deleteDoc, updateDocDept } from '../api.js'
import { toast, confirmDialog, promptDialog } from '../ui.jsx'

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
    // 分阶段进度:上传请求本身黑盒,按大小估算文案切换(真实阶段由后端异步完成)
    const sizeMb = file.size / 1048576
    let phase = 1
    setMsg(`⏳ [1/3] 上传并解析 ${file.name}(${sizeMb.toFixed(1)}MB)…`)
    const timer = setInterval(() => {
      phase += 1
      const labels = {
        2: `⏳ [2/3] 切片与向量化(${sizeMb.toFixed(1)}MB 大文档约需 10-40s)…`,
        3: '⏳ [3/3] 写入索引并发布版本…',
      }
      if (labels[phase]) setMsg(labels[phase])
      if (phase >= 4) clearInterval(timer)
    }, 12000)
    try {
      const d = deptInput.split(',').map(s => s.trim()).filter(Boolean)
      const r = await upload(file, d)
      clearInterval(timer)
      const pending = r.images_pending
        ? '📄 图片描述正在后台生成(约 10-30s 后可检索图片内容)'
        : ''
      setMsg(`✅ 入库成功：${r.chunk_count} 个切片，版本 v${r.version}，doc_id ${r.doc_id}。${pending}`)
      toast(`「${file.name}」入库完成`, 'success')
      await load()
    } catch (err) {
      clearInterval(timer)
      setMsg('上传失败：' + err.message)
      toast('上传失败：' + err.message, 'error')
    }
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

  async function onRemove(d) {
    const ok = await confirmDialog({
      title: '删除文档',
      message: `「${d.title}」将被永久删除：全部版本的切片与索引同步清除，不可恢复。`,
      confirmText: '确认删除', danger: true,
    })
    if (!ok) return
    try {
      const r = await deleteDoc(d.doc_id)
      toast(`已删除「${r.title}」：清除 ${r.chunks_removed} 个切片`, 'success')
      await load()
    } catch (e) { toast('删除失败：' + e.message, 'error') }
  }

  async function onFixDept(d) {
    const raw = await promptDialog({
      title: '修改可见部门',
      label: '可见部门(逗号分隔,多部门如 dept_tech, dept_hr)',
      message: `调整「${d.title}」的可见范围:检索在召回阶段按部门过滤,改完立即生效。`,
      initialValue: d.dept.join(', ') || '',
      placeholder: 'dept_tech, dept_hr',
      confirmText: '保存',
    })
    if (raw == null) return
    const dept = raw.split(',').map(s => s.trim()).filter(Boolean)
    if (!dept.length) { toast('部门不能为空', 'error'); return }
    try {
      await updateDocDept(d.doc_id, dept)
      toast(`「${d.title}」可见部门已更新为 ${dept.join(', ')}`, 'success')
      await load()
    } catch (e) { toast('修改失败：' + e.message, 'error') }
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
            {busy ? '处理中…' : '选择 PDF / TXT / MD / Word / Excel / PPT'}
                      <input type="file" accept=".pdf,.txt,.md,.text,.docx,.xlsx,.pptx" onChange={onUpload} disabled={busy} />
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
          <thead><tr><th>文档</th><th>当前版本</th><th>状态</th><th>可见部门</th><th>doc_id</th><th>操作</th></tr></thead>
          <tbody>{docs.length === 0 ? <tr><td colSpan="6" className="hint">暂无文档</td></tr> :
            docs.map(d => <tr key={d.doc_id}>
              <td><b>{d.title}</b></td><td>v{d.current_version}</td>
              <td><span className={d.status === 'active' ? 'ok' : ''}>{d.status}</span></td>
              <td>{d.dept.join(', ') || <span className="hint">未分配（受限用户不可见）</span>}</td>
              <td><code>{d.doc_id}</code></td>
              <td>
                <button onClick={() => onFixDept(d)}>修改部门</button>{' '}
                <button className="danger" onClick={() => onRemove(d)}>删除</button>
              </td>
            </tr>)}
          </tbody>
        </table>
      </section>
    </div>
  )
}
