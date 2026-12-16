import React, { useState } from 'react'
import { archiveTraces, getMetrics } from '../api.js'

export default function Admin({ mode }) {
  const [msg, setMsg] = useState('')
  const [metrics, setMetrics] = useState(null)

  async function archive() {
    try { const r = await archiveTraces(); setMsg(`已归档 ${r.archived} 条，保留期 ${r.retention_days} 天`) }
    catch (e) { setMsg('归档失败：' + e.message) }
  }
  async function refresh() {
    try { setMetrics(await getMetrics()); setMsg('指标已刷新') } catch (e) { setMsg(e.message) }
  }

  const issues = mode?.config_issues || []
  const b = mode?.backends || {}

  return (
    <div className="page">
      <div className="page-head"><h2>系统管理</h2>
        <span className="sub">运行模式 · 配置合规 · 数据治理</span></div>
      {msg && <div className="banner">{msg}</div>}

      <div className="grid2">
        <section className="card">
          <h3>运行模式</h3>
          <table className="tbl">
            <tbody>
              <tr><td>存储</td><td><b>{b.storage || '—'}</b></td></tr>
              <tr><td>Embedding</td><td><b>{b.embed || '—'}</b>（dim {mode?.embed_dim ?? '—'}）</td></tr>
              <tr><td>LLM 网关</td><td><b>{b.llm || '—'}</b></td></tr>
              <tr><td>身份</td><td><b>{b.auth || '—'}</b></td></tr>
              <tr><td>状态</td><td className={mode?.status === 'ok' ? 'ok' : 'warn'}>{mode?.status || '—'}</td></tr>
            </tbody>
          </table>
        </section>
        <section className="card">
          <h3>生产配置校验 <span className={issues.length ? 'warn' : 'ok'}>{issues.length ? `${issues.length} 项告警` : '通过'}</span></h3>
          {issues.length === 0 ? <p className="hint">✓ JWT 密钥、CORS 白名单、平台网关、钉钉凭证均符合生产要求。</p> :
            <ul className="issues">{issues.map((i, n) => <li key={n}>{i}</li>)}</ul>}
          <p className="hint">设 STRICT_PRODUCTION=true 时，存在告警将直接拒绝启动——带病上线比停机更危险。</p>
        </section>
      </div>

      <div className="grid2">
        <section className="card">
          <h3>限流与熔断</h3>
          <pre className="json">{JSON.stringify({ limiter: mode?.limiter, breaker: mode?.breaker }, null, 1)}</pre>
          <p className="hint">/chat 与 /search 各自独立窗口；同一 provider 连续失败触发共享退避，
            模型不可用时自动降级为纯检索模式。</p>
        </section>
        <section className="card">
          <h3>数据治理</h3>
          <div className="row">
            <button onClick={archive}>执行 trace 归档</button>
            <button className="ghost" onClick={refresh}>刷新指标</button>
          </div>
          <p className="hint">trace 全量留存不采样（bad case 不可预测），但设保留期避免表无限膨胀。
            生产中由 cron 每日调用 /admin/archive-traces。</p>
          {metrics && <pre className="json">{JSON.stringify(metrics, null, 1)}</pre>}
        </section>
      </div>

      <section className="card">
        <h3>上线检查清单</h3>
        <ul className="checklist">
          <li>MySQL 定时备份（mysqldump）+ 备份恢复演练，明确 RTO/RPO</li>
          <li>钉钉应用凭证与通讯录同步任务，部门映射为业务部门编码</li>
          <li>按用户组灰度放量（small group → 部门 → 全员），current_version 指针可秒级回滚</li>
          <li>平台网关 trace_id 透传与 metadata 成本归因已打通</li>
          <li>评测集替换为真实业务问答，回归门禁指标不退步才发版</li>
          <li>Milvus 故障重建演练通过（可从 MySQL 完整恢复）</li>
        </ul>
        <p className="hint">详见 docs/部署与运维手册.md</p>
      </section>
    </div>
  )
}
