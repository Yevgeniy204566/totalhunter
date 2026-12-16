import { useState } from 'react'
import { api } from '../api.js'

// Пресет учёта сундуков целиком (владелец 2026-12-16): сохранить методику клана и загрузить её в другой ростер.
// dirty — в кабинете есть несохранённые правки: сервер сохраняет в пресет только то, что уже записано.
export default function ChestPresetBar({ slug, clan, cx, dirty, list, onListChange, onLoaded }) {
  const [name, setName] = useState(clan || '')
  const [choice, setChoice] = useState('')
  const [confirm, setConfirm] = useState('') // '' | 'save' | 'load' | 'delete'
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const presets = list?.presets || []
  const chosen = presets.find(p => String(p.id) === choice) || presets[0]
  const cleanName = name.trim().replace(/\s+/g, ' ')

  async function run(action, done) {
    setBusy(true); setNote(''); setConfirm('')
    try {
      await action()
      await done()
    } catch (e) { setNote(e.message) }
    setBusy(false)
  }
  const doSave = () => run(() => api.chestPresetSave(slug, cleanName),
    async () => { await onListChange(); setNote(cx.fullPresetSaved) })
  const doLoad = () => run(() => api.chestPresetLoad(slug, chosen.id),
    async () => { await onLoaded(); setNote(cx.fullPresetLoaded) })
  const doDelete = () => run(() => api.chestPresetDelete(chosen.id),
    async () => { await onListChange(); setChoice(''); setNote(cx.fullPresetDeleted) })

  function askSave() {
    setNote('')
    if (dirty) { setNote(cx.fullPresetDirty); return }
    if (presets.some(p => p.mine && p.name === cleanName)) setConfirm('save')
    else doSave()
  }

  const row = { display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', marginTop: 10 }
  const confirmText = { save: cx.fullPresetConfirmSave, load: cx.fullPresetConfirmLoad, delete: cx.fullPresetConfirmDelete }[confirm]
  const confirmRun = { save: doSave, load: doLoad, delete: doDelete }[confirm]
  return (
    <div className="chest-season-card">
      <div className="season-subtitle">{cx.fullPresetTitle}</div>
      <div style={{ fontSize: 16 }}>{cx.fullPresetHint} {list?.public_author ? cx.fullPresetPublic : cx.fullPresetPrivate}</div>
      <div style={row}>
        <input className="input-dark notranslate" translate="no" style={{ width: 220, maxWidth: '100%' }} maxLength={60}
          aria-label={cx.fullPresetName} placeholder={cx.fullPresetName} value={name}
          onChange={e => { setName(e.target.value); setConfirm('') }} />
        <button type="button" className="chest-pill-btn chest-pill-btn--primary" disabled={busy || !cleanName || !list}
          onClick={askSave}>{cx.fullPresetSaveBtn}</button>
      </div>
      {presets.length > 0 && (
        <div style={row}>
          <select className="input-dark notranslate" translate="no" style={{ width: 220, maxWidth: '100%' }}
            aria-label={cx.fullPresetPick} value={String(chosen.id)}
            onChange={e => { setChoice(e.target.value); setConfirm(''); setNote('') }}>
            {presets.map(p => <option key={p.id} value={String(p.id)}>{p.name}</option>)}
          </select>
          <button type="button" className="chest-pill-btn chest-pill-btn--green" disabled={busy}
            onClick={() => { setNote(''); setConfirm('load') }}>{cx.loadPresetBtn}</button>
          {chosen.mine && <button type="button" className="chest-pill-btn chest-pill-btn--danger" disabled={busy}
            onClick={() => { setNote(''); setConfirm('delete') }}>{cx.fullPresetDeleteBtn}</button>}
        </div>
      )}
      {confirm && (
        <div style={row}>
          <span style={{ fontSize: 16, color: '#F87171' }}>
            <b translate="no" className="notranslate">{confirm === 'save' ? cleanName : chosen?.name}</b>: {confirmText}
          </span>
          <button type="button" className="chest-pill-btn chest-pill-btn--solid-danger" onClick={confirmRun}>{cx.fullPresetYes}</button>
          <button type="button" className="chest-pill-btn" onClick={() => setConfirm('')}>{cx.closeSeasonNo}</button>
        </div>
      )}
      {note && <div role="status" style={{ marginTop: 10, fontSize: 16 }}>{note}</div>}
    </div>
  )
}
