// 生产级 UI 反馈组件:Toast 轻提示 + Confirm 模态确认框(全局单例,免 prop 钻透)。
// 替代浏览器原生 alert/confirm —— 带遮罩、圆角卡片、危险操作红按钮、Esc/Enter 键盘支持。
import React from 'react'

let _toastListener = null
let _confirmListener = null
let _promptListener = null

export function toast(msg, type = 'info') {
  _toastListener?.({ msg, type })
}

export function confirmDialog(opts) {
  // opts: { title, message, confirmText, cancelText, danger }
  return new Promise(resolve => {
    _confirmListener?.({ ...opts, _resolve: resolve })
  })
}

export function promptDialog(opts) {
  // opts: { title, label?, message?, initialValue?, placeholder?, confirmText?, danger? }
  // resolve(输入字符串) 或 resolve(null)=取消
  return new Promise(resolve => {
    _promptListener?.({ ...opts, _resolve: resolve })
  })
}

export function FeedbackHost() {
  const [toasts, setToasts] = React.useState([])
  const [dialog, setDialog] = React.useState(null)
  const [promptState, setPromptState] = React.useState(null)
  const [promptVal, setPromptVal] = React.useState('')

  React.useEffect(() => {
    _toastListener = t => {
      const id = Math.random().toString(36).slice(2)
      setToasts(list => [...list, { ...t, id }])
      setTimeout(() => setToasts(list => list.filter(x => x.id !== id)), 2600)
    }
    _confirmListener = d => setDialog(d)
    _promptListener = d => {
      setPromptVal(d.initialValue || '')
      setPromptState(d)
    }
    return () => {
      _toastListener = null; _confirmListener = null; _promptListener = null
    }
  }, [])

  function settle(ok) {
    dialog?._resolve(ok)
    setDialog(null)
  }

  function settlePrompt(val) {
    promptState?._resolve(val)
    setPromptState(null)
  }

  React.useEffect(() => {
    if (!dialog && !promptState) return
    const onKey = e => {
      if (promptState) {
        if (e.key === 'Escape') settlePrompt(null)
        return   // 输入型模态不用 Enter 直通,避免误提交;表单 onSubmit 里处理
      }
      if (e.key === 'Escape') settle(false)
      if (e.key === 'Enter') settle(true)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [dialog, promptState])

  return <>
    <div className="toast-stack">
      {toasts.map(t => <div key={t.id} className={`toast toast-${t.type}`}>{t.msg}</div>)}
    </div>
    {dialog && <div className="modal-mask" onClick={() => settle(false)}>
      <div className="modal-card" onClick={e => e.stopPropagation()}>
        <h3 className={dialog.danger ? 'danger' : ''}>{dialog.title || '确认操作'}</h3>
        <p className="modal-msg">{dialog.message}</p>
        <div className="modal-btns">
          <button className="ghost" onClick={() => settle(false)}>{dialog.cancelText || '取消'}</button>
          <button className={dialog.danger ? 'danger' : ''} autoFocus
            onClick={() => settle(true)}>{dialog.confirmText || '确定'}</button>
        </div>
      </div>
    </div>}
    {promptState && <div className="modal-mask" onClick={() => settlePrompt(null)}>
      <div className="modal-card" onClick={e => e.stopPropagation()}>
        <h3>{promptState.title || '输入'}</h3>
        {promptState.message && <p className="modal-msg">{promptState.message}</p>}
        <form onSubmit={e => { e.preventDefault(); settlePrompt(promptVal) }}>
          {promptState.label && <label className="lbl" style={{ display: 'block', marginBottom: 6 }}>{promptState.label}</label>}
          <input className="inp" autoFocus value={promptVal}
            placeholder={promptState.placeholder || ''}
            onChange={e => setPromptVal(e.target.value)} />
          <div className="modal-btns" style={{ marginTop: 16 }}>
            <button type="button" className="ghost" onClick={() => settlePrompt(null)}>
              {promptState.cancelText || '取消'}</button>
            <button type="submit">{promptState.confirmText || '确定'}</button>
          </div>
        </form>
      </div>
    </div>}
  </>
}
