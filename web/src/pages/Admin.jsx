import React, { useEffect, useState } from 'react'
import { archiveTraces, getMetrics, getConfig, setConfig,
         getSecurity, setDingTalkCredentials, switchAuthMode } from '../api.js'
import { toast } from '../ui.jsx'

export default function Admin({ mode }) {
  const [msg, setMsg] = useState('')
  const [metrics, setMetrics] = useState(null)
  const [cfg, setCfg] = useState(null)
  const [secretInput, setSecretInput] = useState('')
  const [retentionInput, setRetentionInput] = useState('')
  const [passthrough, setPassthrough] = useState(false)
  const [savingCfg, setSavingCfg] = useState(false)
  const [rrBackend, setRrBackend] = useState('off')
  const [rrCand, setRrCand] = useState('')
  const [rrTopN, setRrTopN] = useState('')
  const [budgetInput, setBudgetInput] = useState('')
  const [imgBackend, setImgBackend] = useState('vlm-api')
  const [sec, setSec] = useState(null)
  const [dd, setDd] = useState({ corp_id: '', client_id: '', client_secret: '' })
  const [switching, setSwitching] = useState(false)

  async function loadConfig() {
    try {
      const c = await getConfig()
      setCfg(c); setPassthrough(!!c.allow_search_dept_passthrough)
      setRetentionInput(c.trace_retention_days != null ? String(c.trace_retention_days) : '')
      if (c.rerank) {
        setRrBackend(c.rerank.backend); setRrCand(String(c.rerank.candidates ?? ''))
        setRrTopN(String(c.rerank.top_n ?? ''))
      }
      if (c.image) setImgBackend(c.image.backend)
      if (c.context_token_budget != null) setBudgetInput(String(c.context_token_budget))
    } catch (e) { /* 非 admin 角色会 403,静默 */ }
  }
  useEffect(() => { loadConfig(); loadSecurity() }, [])

  async function loadSecurity() {
    try { setSec(await getSecurity()) } catch { /* 非 admin 403 静默 */ }
  }

  async function saveDingTalk() {
    if (!dd.corp_id || !dd.client_id || dd.client_secret.length < 8) {
      toast('请填写完整的 corp_id / client_id / client_secret(≥8位)', 'bad'); return
    }
    setSwitching(true)
    try {
      const r = await setDingTalkCredentials(dd)
      toast('凭证已验证并保存' + (r.issues?.length ? `（剩余体检项 ${r.issues.length}）` : '（体检全绿）'), 'ok')
      setDd({ corp_id: '', client_id: '', client_secret: '' })
      await loadSecurity()
    } catch (e) { toast('验证/保存失败：' + e.message, 'bad') }
    finally { setSwitching(false) }
  }

  async function doSwitchAuth() {
    if (!confirm('确认切换到钉钉登录？切换后 dev 假登录立即关闭，未配置钉钉的用户将无法登录。')) return
    setSwitching(true)
    try {
      const r = await switchAuthMode()
      toast(`已切换到 ${r.auth_mode}` + (r.issues?.length ? `（剩余体检项 ${r.issues.length}）` : '，体检全绿'), 'ok')
      await loadSecurity()
    } catch (e) { toast('切换失败：' + e.message, 'bad') }
    finally { setSwitching(false) }
  }

  async function saveConfig(patch, okMsg) {
    setSavingCfg(true)
    try {
      const r = await setConfig(patch)
      toast(okMsg, 'ok')
      setSecretInput('')
      await loadConfig()
      if (r.config_issues?.length) setMsg(`已保存。剩余告警 ${r.config_issues.length} 项：${r.config_issues[0]}`)
      else setMsg('已保存,配置校验全绿(左侧状态将在 30 秒内自动转绿)')
    } catch (e) { toast('保存失败:' + e.message, 'bad'); setMsg('保存失败:' + e.message) }
    finally { setSavingCfg(false) }
  }

  function genSecret() {
    const arr = new Uint8Array(32)
    crypto.getRandomValues(arr)
    const s = btoa(String.fromCharCode(...arr)).replace(/[+/=]/g, '').slice(0, 40)
    setSecretInput(s)
    toast('已生成随机密钥,点「保存」生效', 'ok')
  }

  async function saveAll() {
    const patch = { allow_search_dept_passthrough: passthrough }
    if (secretInput.trim()) patch.service_shared_secret = secretInput.trim()
    const rr = parseInt(retentionInput, 10)
    if (Number.isFinite(rr) && rr > 0 && rr !== cfg?.trace_retention_days) patch.trace_retention_days = rr
    if (!secretInput.trim() && cfg && !cfg.service_shared_secret_set) {
      toast('密钥为空:请生成或输入一个强随机值', 'bad'); return
    }
    saveConfig(patch, '配置已保存并即时生效')
  }

  async function saveRerank() {
    const patch = { rerank_backend: rrBackend }
    const cand = parseInt(rrCand, 10), topn = parseInt(rrTopN, 10), bud = parseInt(budgetInput, 10)
    if (Number.isFinite(cand) && cand !== cfg?.rerank?.candidates) patch.rerank_candidates = cand
    if (Number.isFinite(topn) && topn !== cfg?.rerank?.top_n) patch.rerank_top_n = topn
    if (Number.isFinite(bud) && bud >= 200 && bud !== cfg?.context_token_budget) patch.context_token_budget = bud
    if (topn > cand) { toast('TopN 不能大于候选数', 'bad'); return }
    saveConfig(patch, rrBackend === 'local' && cfg?.rerank?.backend !== 'local'
      ? '已开启本地精排(模型后台加载约 30s,无需重启)'
      : '精排配置已保存并即时生效')
  }

  async function saveImage() {
    saveConfig({ image_backend: imgBackend },
      imgBackend === 'vlm-api' ? '图片理解已开启:下次入库生效(仅影响新文档)'
      : '图片理解已关闭:入库将跳过图片')
  }

  async function archive() {
    try { const r = await archiveTraces(); setMsg(`已清理 ${r.archived} 条超期 trace（当前保留期 ${r.retention_days} 天，更早的才会被清）。0 条 = 没有超期数据，属正常`) }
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
        <section className="card">
          <h3>生产安全 <span className="hint">体检实时 · 热更新 · 失败不落盘</span></h3>
          {sec && <>
            <table className="tbl" style={{ marginBottom: 10 }}>
              <tbody>
                <tr><td>认证模式</td>
                  <td className={sec.auth_mode === 'dingtalk' ? 'ok' : 'warn'}>
                    <b>{sec.auth_mode}</b>
                    {sec.auth_mode === 'dev' && ' —— 假登录开放，任何知道端口的人可进入'}</td></tr>
                <tr><td>JWT 密钥</td>
                  <td className={sec.jwt_secret_is_default ? 'warn' : 'ok'}>
                    {sec.jwt_secret_is_default ? '仍是开发默认值' : '✓ 已是强随机值'}</td></tr>
                <tr><td>钉钉凭证</td>
                  <td>{Object.entries(sec.dingtalk_credential_set).map(([k, v]) => (
                    <span key={k} style={{ marginRight: 10 }}>
                      {k}: {v ? <code>{v}</code> : <span className="warn">未设置</span>}
                    </span>))}</td></tr>
                <tr><td>透传开关</td>
                  <td className={sec.passthrough_open ? 'warn' : 'ok'}>
                    {sec.passthrough_open ? '开(安全降级)' : '✓ 关闭'}</td></tr>
                <tr><td>强校验</td>
                  <td className={sec.strict_production ? 'ok' : 'warn'}>
                    {sec.strict_production ? '✓ STRICT_PRODUCTION=true' : '未开启(启动不拦截告警)'}</td></tr>
                <tr><td>演示通道</td>
                  <td className={sec.demo_login_open ? 'warn' : 'ok'}>
                    {sec.demo_login_open
                      ? `开（钉钉模式下 ?demo=1 可进固定演示账号 ${'—— 演示完请关闭'}）`
                      : (sec.auth_mode === 'dingtalk'
                        ? '关闭（开源用户跑 dev 模式无需关心）'
                        : 'dev 模式本身即演示形态')}</td></tr>
              </tbody>
            </table>
            {sec.auth_mode === 'dev' && <>
              <p className="hint" style={{ margin: '6px 0' }}>
                ① 填写钉钉应用凭证（Open Platform → 应用凭证），保存时后端会先<b>真实验证连通</b>（调 gettoken），失败不落盘；② 验证通过后点切换，dev 假登录立即关闭。回退 dev 不提供界面通道——请登宿主机改 .env。</p>
              <div className="dev-controls" style={{ marginBottom: 6 }}>
                <input className="inp" style={{ flex: 1 }} placeholder="CorpId（企业 ID）"
                  value={dd.corp_id} onChange={e => setDd({ ...dd, corp_id: e.target.value })} />
                <input className="inp" style={{ flex: 1 }} placeholder="AppKey（client_id）"
                  value={dd.client_id} onChange={e => setDd({ ...dd, client_id: e.target.value })} />
                <input className="inp" style={{ flex: 1 }} type="password" placeholder="AppSecret（≥8 位，不回显）"
                  value={dd.client_secret} onChange={e => setDd({ ...dd, client_secret: e.target.value })} />
                <button className="primary" disabled={switching}
                  onClick={saveDingTalk}>{switching ? '验证中…' : '验证并保存'}</button>
              </div>
              <button className="primary" disabled={switching}
                onClick={doSwitchAuth}>② 切换到钉钉登录（单向）</button>
            </>}
            {sec.auth_mode === 'dingtalk' &&
              <div style={{ marginTop: 8, display: 'flex', gap: 8, alignItems: 'center' }}>
                <button className="ghost" disabled={switching}
                  onClick={async () => {
                    setSwitching(true)
                    try {
                      const r = await setConfig({ allow_demo_login: !sec.demo_login_open })
                      toast(`演示通道已${r.updated?.includes('allow_demo_login') ? (sec.demo_login_open ? '关闭' : '开启') : '…'}（每次演示登录都有审计日志）`, 'ok')
                      await loadSecurity()
                    } catch (e) { toast('操作失败：' + e.message, 'bad') }
                    finally { setSwitching(false) }
                  }}>{sec.demo_login_open ? '关闭演示通道' : '开启演示通道（开源/演示场景）'}</button>
                <span className="hint">开启后链接带 ?demo=1 可进固定演示账号；正常用户入口不变</span>
              </div>}
            {sec.issues?.length > 0 &&
              <ul className="issues" style={{ marginTop: 8 }}>
                {sec.issues.map((i, n) => <li key={n}>{i}</li>)}</ul>}
          </>}
        </section>
      </div>

      <section className="card">
        <h3>运行时配置 <span className="hint">界面直改 · 即时生效 · 写回 .env(重启不丢)</span></h3>
        <div className="row" style={{ alignItems: 'center', gap: 10 }}>
          <span style={{ minWidth: 120 }}><b>服务共享密钥</b></span>
          {cfg?.service_shared_secret_set
            ? <span className="ok">✓ 已设置(明文不回显)</span>
            : <span className="warn">未设置 —— /search 中台服务通道不可用(对应左侧告警)</span>}
        </div>
        <div className="row" style={{ gap: 8, marginTop: 6 }}>
          <input className="inp" type="password" placeholder="输入新密钥(强随机值,不含空白)"
            value={secretInput} onChange={e => setSecretInput(e.target.value)} style={{ flex: 1 }} />
          <button className="ghost" onClick={genSecret}>生成随机密钥</button>
        </div>
        <div className="row" style={{ gap: 12, marginTop: 8, alignItems: 'center' }}>
          <label style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={passthrough}
              onChange={e => setPassthrough(e.target.checked)} />
            允许 /search 请求体透传部门(旧契约兼容,生产勿开)
          </label>
          <span>trace 保留期(天)</span>
          <input className="inp" style={{ width: 90 }} value={retentionInput}
            onChange={e => setRetentionInput(e.target.value)} />
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <button onClick={saveAll} disabled={savingCfg || !cfg}>
            {savingCfg ? '保存中…' : '保存并即时生效'}</button>
          <span className="hint">无需重启后端;左侧运行模式状态 30 秒内自动刷新转绿</span>
        </div>
      </section>

      <section className="card">
        <h3>检索精排与上下文 <span className="hint">Rerank 延迟/质量平衡 · 界面直改 · 即时生效</span></h3>
        <div className="row" style={{ gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <span style={{ minWidth: 96 }}><b>精排后端</b></span>
          <label style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
            <input type="radio" checked={rrBackend === 'local'}
              onChange={() => setRrBackend('local')} /> local(bge-reranker-v2-m3)
          </label>
          <label style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
            <input type="radio" checked={rrBackend === 'off'}
              onChange={() => setRrBackend('off')} /> off(关闭,只走 RRF 融合序)
          </label>
          {cfg?.rerank && <span className={cfg.rerank.ready ? 'ok' : 'warn'}>
            {cfg.rerank.backend === 'local'
              ? (cfg.rerank.ready ? '✓ 模型已就绪' : '⏳ 模型加载中(约 30s)…')
              : '精排关闭'}</span>}
        </div>
        <div className="row" style={{ gap: 12, marginTop: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <span>精排候选数</span>
          <input className="inp" style={{ width: 70 }} value={rrCand}
            onChange={e => setRrCand(e.target.value)} />
          <span className="hint">CPU 每多 1 个约 +1.5s;8 是延迟/质量平衡点</span>
          <span>送入 LLM 条数</span>
          <input className="inp" style={{ width: 70 }} value={rrTopN}
            onChange={e => setRrTopN(e.target.value)} />
          <span>上下文预算(tokens)</span>
          <input className="inp" style={{ width: 90 }} value={budgetInput}
            onChange={e => setBudgetInput(e.target.value)} />
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <button onClick={saveRerank} disabled={savingCfg || !cfg}>
            {savingCfg ? '保存中…' : '保存并即时生效'}</button>
          <span className="hint">切 local 时模型后台预热,下一个问题自动用上;无需重启后端</span>
        </div>
        <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '14px 0' }} />
        <div className="row" style={{ gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
          <span style={{ minWidth: 96 }}><b>图片理解</b></span>
          <label style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
            <input type="radio" checked={imgBackend === 'vlm-api'}
              onChange={() => setImgBackend('vlm-api')} /> vlm-api(架构图入库时生成描述)
          </label>
          <label style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
            <input type="radio" checked={imgBackend === 'off'}
              onChange={() => setImgBackend('off')} /> off(跳过图片)
          </label>
          {cfg?.image && (cfg.image.backend === 'vlm-api' && !cfg.image.gateway_ready
            ? <span className="warn">⚠ 网关未配置,描述将失败(原图仍保存)</span>
            : <span className="ok">✓ 模型 {cfg.image.model} · 最小 {cfg.image.min_kb}KB · 上限 {cfg.image.max_per_doc} 张/文档</span>)}
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <span className="hint">架构图/流程图在入库时经视觉模型生成结构化描述(可检索),原图保留可在引用中回看。
            网关不可用时自动降级:原图仍保存,仅描述失败,重新入库可补。</span>
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <button className="ghost" onClick={saveImage} disabled={savingCfg || !cfg}>保存图片理解设置</button>
        </div>
      </section>

      <div className="grid2">
        <section className="card">
          <h3>限流与熔断</h3>
          <pre className="json">{JSON.stringify({ limiter: mode?.limiter, breaker: mode?.breaker }, null, 1)}</pre>
          <p className="hint">/chat 与 /search 各自独立窗口；同一 provider 连续失败触发共享退避，
            模型不可用时自动降级为纯检索模式。</p>
        </section>
        <section className="card">
          <h3>数据治理</h3>
          <p className="hint">清理超过保留期（TRACE_RETENTION_DAYS，默认 90 天）的 qa_trace 记录，
            防止 MySQL JSON 字段无限膨胀。注意：当前实现是直接删除（非搬到归档表），
            保留期内的 trace 不受影响——没有超期数据时执行结果为 0 条属正常。</p>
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
