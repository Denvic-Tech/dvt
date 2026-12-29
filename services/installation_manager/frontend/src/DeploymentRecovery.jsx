import { useEffect, useState } from 'react'
import { candidateRequest } from './candidateApi.js'

export function EmergencyRollback({ operation, disabled, run }) {
  const [review, setReview] = useState(false)
  const network = operation.group === 'network'
  const before = operation.before
  const restore = () => run(async () => {
    await candidateRequest('/operator/deployment-settings/' + operation.id + '/rollback', {
      method: 'POST', data: {},
    })
    setReview(false)
  })
  return <section className="wizard-card operator-form" aria-label="Восстановление настроек">
    <h2>{network ? 'Изменение доступа к DVT' : 'Настройка воркеров'}</h2>
    <p>Операция <code>{operation.id}</code></p>
    {operation.stage === 'confirming' ? <p>
      Подтвердите доступ в DVT по основному адресу до {new Date(operation.deadline).toLocaleString('ru-RU', { dateStyle: 'medium', timeStyle: 'long' })}.
      Без подтверждения мастер вернёт прежние настройки.
    </p> : <p role="status">{operation.detail || 'Мастер применяет и проверяет настройки.'}</p>}
    {['confirming', 'recovery_required'].includes(operation.stage) && <>
      <p>Прежние настройки — {network
        ? before.network.bindings.map(row => (row.address.includes(':') ? '[' + row.address + ']' : row.address) + ':' + row.port).join(', ')
        : 'воркеров ' + before.workers.count}.</p>
      {network && <p>Основной адрес до изменения — {before.network.public_urls[0]}</p>}
      <div className="operator-actions">
        {review ? <>
          <button type="button" className="btn" disabled={disabled} onClick={() => setReview(false)}>Отмена</button>
          <button type="button" className="primary" disabled={disabled} onClick={restore}>Подтвердить возврат</button>
        </> : <button type="button" className="btn" disabled={disabled} onClick={() => setReview(true)}>
          Вернуть прежние настройки
        </button>}
      </div>
    </>}
  </section>
}

export function RestoreNetwork({ operationId, disabled }) {
  const path = '/operator/operations/' + operationId + '/restore-network'
  const [info, setInfo] = useState(null)
  const [draft, setDraft] = useState({})
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    let stopped = false
    candidateRequest(path).then(result => {
      if (stopped) return
      setInfo(result)
      setDraft(result?.replacements ?? {})
    }, error => { if (!stopped) setMessage(error.message) })
    return () => { stopped = true }
  }, [path])

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setMessage('')
    try {
      setInfo(await candidateRequest(path, { method: 'POST', data: draft }))
      setMessage('Привязки проверены. Подтвердите запуск восстановленного DVT.')
    } catch (error) {
      setMessage(error.message)
    } finally {
      setBusy(false)
    }
  }
  if (!info?.missing.length) return message && <p role="alert">{message}</p>
  return <form className="wizard-card operator-form" onSubmit={save}>
    <h2>Адреса на новом сервере</h2>
    <p>Указанных в копии IP нет на этом сервере. Выберите замену перед запуском DVT.
      Порты сохранятся. Мастер заменит IP в прямых ссылках и сохранит доменные имена.</p>
    {info.missing.map(ip => <label key={ip} className="field">
      {ip} · порты {info.network.bindings.filter(row => row.address === ip).map(row => row.port).join(', ')}
      <select required value={draft[ip] || ''} disabled={disabled || busy}
        onChange={event => setDraft({ ...draft, [ip]: event.target.value })}>
        <option value="">Выберите новый IP</option>
        {info.interfaces.map(row => <option key={row.name + row.address} value={row.address}>
          {row.address} · {row.name}
        </option>)}
      </select>
    </label>)}
    <button type="submit" className="btn" disabled={disabled || busy}>Проверить и сохранить привязки</button>
    {message && <p role="status">{message}</p>}
  </form>
}
