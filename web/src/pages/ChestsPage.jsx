import { useEffect, useRef, useState, Fragment } from 'react'
import { api } from '../api.js'
import ChestPresetBar from '../components/ChestPresetBar.jsx'
import { useLang } from '../lang.js'
import { DASHBOARD as D_RU } from '../dashboard_content.js'
import { DASHBOARD as D_EN } from '../dashboard_content.en.js'
import { useMeta } from '../hooks/useMeta.js'
import ChestSummaryTable from '../components/ChestSummaryTable.jsx'
import ChestGuide from '../components/ChestGuide.jsx'
import MixerTab from '../components/MixerTab.jsx'
import { suggestNames } from '../lib/nameSuggest.js'
import { createKeyedGuard } from '../lib/keyedGuard.js'
import { expandAliasRows } from '../lib/playerAliases.js'
import { expandChestRows } from '../lib/chestRows.js'
import { DEFAULT_SETTINGS } from '../lib/emcQuota.js'
import { chestGroup, groupColor, isEmcId, isEpicCryptId } from '../lib/chestGroups.js'

const RANKS = ['', 'Глава', 'Старший', 'Офицер', 'Ветеран', 'Рядовой']
const TIERS = ['5', '6', '7', '8', '9']
const CUSTOM_TYPE = '__custom__'

// Нейтральный домен публичных страниц: тот же путь, что у родной ссылки (/c/229/feniks)
const NEUTRAL_ORIGIN = 'https://clbx.date'
function neutralUrl(publicUrl) {
  try { return NEUTRAL_ORIGIN + new URL(publicUrl).pathname } catch { return NEUTRAL_ORIGIN }
}

function parseTroop(troop_level) {
  if (!troop_level) return { g: '', s: '', m: '' }
  const mat = troop_level.match(/G(\d+) S(\d+) M(\d+)/)
  return mat ? { g: mat[1], s: mat[2], m: mat[3] } : { g: '', s: '', m: '' }
}

function displayName(row, catalogOptions) {
  if (row.raw_type) return row.raw_type
  if (row.custom_name) return row.custom_name
  if (row.catalog_id) {
    const opt = catalogOptions.find(o => o.catalog_id === row.catalog_id)
    if (opt) return opt.label
  }
  return '—'
}

// Mirrors ChestSummaryPage.jsx's formatPeriodPoint — same data contract (ISO
// datetime from chest_history.py), duplicated here since there's no shared
// utils module for this small pure helper.
function formatPeriodPoint(isoString) {
  const [datePart, timePart] = isoString.split('T')
  const [, mo, d] = datePart.split('-').map(Number)
  const [h, mi] = (timePart || '00:00:00').split(':').map(Number)
  return `${String(d).padStart(2, '0')}.${String(mo).padStart(2, '0')} ${String(h).padStart(2, '0')}:${String(mi).padStart(2, '0')}`
}

// Цвет «Учёта» (владелец 2026-09-26): не в учёте — бледно-красный, квоты — от бледно- к
// насыщенно-зелёному; «В учёте» — без подсветки.
const ACCOUNTING_BG = {
  off: { background: 'rgba(248,113,113,0.16)', borderColor: 'rgba(248,113,113,0.45)' },
  on:  {},
  1:   { background: 'rgba(74,222,128,0.12)', borderColor: 'rgba(74,222,128,0.35)' },
  2:   { background: 'rgba(74,222,128,0.26)', borderColor: 'rgba(74,222,128,0.55)' },
  3:   { background: 'rgba(74,222,128,0.42)', borderColor: 'rgba(74,222,128,0.75)' },
}

// Порядок сортировки «Учёта» (владелец 2026-09-29): квоты по номеру → «В учёте» → «Не в учёте»
function accountingRank(row) {
  if (row.quota_slot) return row.quota_slot
  return row.is_in_pattern ? 10 : 20
}

// Столбцы «Очки» и «Итого» сортируются тем же снимком порядка, что и «Учёт» (владелец 2026-10-19)
const ROSTER_SORT_VALUE = {
  acc:    accountingRank,
  points: row => row.points || 0,
  total:  row => row.total_ever || 0,
}

// Порядок «Общих норм клана» при открытии (владелец 2026-11-07): эпические склепы → EMC → остальные позиции
// в учёте → всё прочее. Только порядок показа: учёт и расчёт норм не затрагиваются.
function defaultRank(row) {
  const id = row.catalog_id
  if (isEpicCryptId(id)) return 0
  if (isEmcId(id) || row.quota_slot === 2) return 1
  return (row.is_in_pattern || row.quota_slot) ? 2 : 3
}

function accountingOrder(rows, dir, key = 'acc') {
  if (key === 'default') return rows.map((row, i) => ({ i, r: defaultRank(row) })).sort((a, b) => a.r - b.r || a.i - b.i).map(x => x.i)
  const sign = dir === 'desc' ? -1 : 1
  const value = ROSTER_SORT_VALUE[key] || accountingRank
  return rows.map((row, i) => ({ i, r: value(row) }))
    .sort((a, b) => sign * (a.r - b.r))
    .map(x => x.i)
}

/* Квот две (владелец 2026-10-20): слот 1 «Crypts» (склепы и цитадели), слот 2 «EMC» (эпические
   монстры); «Всего» — не квота, а итог по обеим на странице. «Персонализированный учёт по уровню
   Героя» включается отдельно на каждой квоте: клан вправе взять только часть. Цвет карточки =
   цвет этой квоты в списке «Учёт». Рычаги шкалы (множитель нормы / очков) — общие. */
const DEFAULT_PERSONAL = { crypts: false, emc: false, norm: 1, weights: 1, ranges: [] }
const DEFAULT_QUOTAS = [{ slot: 1, name: 'Crypts', target: '', mode: 'fixed' }, { slot: 2, name: 'EMC', target: '', mode: 'fixed' }]

// Типы для «Пульта» — из вкладки «Сундуки» (главная, задаёт правила): сундуки в учёте с каталожным
// именем; подпись — как во вкладке «Сундуки»: «Своё название», а если его нет — «Официальный сундук»
// (каталожное имя, полностью, без сокращений). Сырой OCR из бота (raw_type) в подпись не берём. Считается на лету,
// поэтому правки вкладки «Сундуки» видны в пульте сразу, ещё до сохранения.
function mixerTypes(rows) {
  const seen = new Set()
  const out = []
  for (const r of rows) {
    if (!r.catalog_id || !(r.is_in_pattern || r.quota_slot) || seen.has(r.catalog_id)) continue
    seen.add(r.catalog_id)
    out.push({ id: r.catalog_id, label: r.custom_name || r.catalog_id,
               points: Number(r.points) || 0, slot: r.quota_slot || null })
  }
  return out
}

// Все типы сундуков клана для кнопки «+ Добавить сундук» в редакторе пресета: полный каталог клана
// (catalog_options, включая «Свои типы») и все строки вкладки «Сундуки», не только те, что в учёте.
function allChestTypes(rows, catalogOptions) {
  const out = new Map()
  for (const o of catalogOptions || []) if (o.catalog_id) out.set(o.catalog_id, o.label || o.catalog_id)
  for (const r of rows) {
    if (!r.catalog_id) continue
    out.set(r.catalog_id, r.custom_name ? `${r.custom_name} (${r.catalog_id})` : (out.get(r.catalog_id) || r.catalog_id))
  }
  return [...out].map(([id, label]) => ({ id, label }))
}

// Подпись настроек пульта (персонализация + рычаги EMC + названия/цели квот) для индикатора «не сохранено»
const mixerSig = s => JSON.stringify([s?.personal, (s?.quotas || []).map(q => [q.slot, q.name, String(q.target ?? ''), q.emc])])

export function QuotaEditor({ quotas, personal, cx, onChange, onPersonal, onOpenEmc, inMixer = false }) {
  const set = (slot, field, value) => onChange(quotas.map(q => (q.slot === slot ? { ...q, [field]: value } : q)))
  const flag = { 1: 'crypts', 2: 'emc' }
  return (
    <div className="quota-block">
      <div className="season-subtitle">{cx.quotasLabel}</div>
      <div className="quota-grid">
        {quotas.map(q => {
          const on = !!personal[flag[q.slot]]
          return (
            <div key={q.slot} className={`quota-card quota-card--${q.slot}`}>
              <div className="quota-card-head"><span>{cx.accLegendQuotaShort} {q.slot}</span></div>
              <label className="quota-row">
                <span>{cx.quotaName}</span>
                <input className="input-dark" maxLength={40}
                  value={q.name} onChange={e => set(q.slot, 'name', e.target.value)} />
              </label>
              {!on && (
                <label className="quota-row">
                  <span>{cx.quotaTarget}</span>
                  <input className="input-dark" type="number" min={0} placeholder={cx.quotaTargetHint}
                    value={q.target} onChange={e => set(q.slot, 'target', e.target.value)} />
                </label>
              )}
              <label className="quota-check">
                <input type="checkbox" checked={on}
                  onChange={e => onPersonal({ ...personal, [flag[q.slot]]: e.target.checked })} />
                {cx.personalByHero}
              </label>
              {on && (
                <div className="quota-hero">
                  <small>{q.slot === 1 ? cx.personalCryptsHint : (inMixer ? cx.quotaPersonalHintHere : cx.quotaPersonalHint)}</small>
                  {q.slot === 2 && onOpenEmc && (
                    <button type="button" className="chest-pill-btn chest-pill-btn--sm" onClick={onOpenEmc}>
                      {cx.openEmcTab}
                    </button>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

// Просмотр норм кланов из «Профиля» без прав правки (владелец 2026-10-28): цель — показать игрокам, как считаются нормы.
// Данные приходят урезанными с сервера (без людей), а блокировка <fieldset disabled> гасит все поля и кнопки панелей.
const NOOP = () => {}
const VIEW_FIELDSET = { border: 0, padding: 0, margin: 0, minWidth: 0 }

function ChestsViewer({ cx, lang, noOwn }) {
  const [cols, setCols] = useState(null)
  const [tabByClan, setTabByClan] = useState({})
  useEffect(() => { api.dashboardChestsView().then(r => setCols(r.collectors || [])).catch(() => setCols([])) }, [])
  if (!cols) return null
  if (cols.length === 0) return noOwn ? <div className="text-muted" style={{ marginTop: 16 }}>{cx.viewerHint}</div> : null

  return (
    <div style={{ marginTop: 32 }}>
      <h3 style={{ marginBottom: 6 }}>{cx.viewerTitle}</h3>
      <div className="text-muted" style={{ marginBottom: 16 }}>{cx.viewerSub}</div>
      {cols.map(c => {
        const key = `${c.kingdom}/${c.clan}`
        const tab = tabByClan[key] || 'chests'
        const quotas = [1, 2].map(slot => {
          const q = (c.quotas || []).find(x => x.slot === slot)
          const d = DEFAULT_QUOTAS[slot - 1]
          return q ? { slot, name: q.name, target: q.target ?? '', mode: q.mode || 'fixed', persisted: true,
                       ...(q.emc ? { emc: q.emc } : {}) } : { ...d }
        })
        const personal = { ...DEFAULT_PERSONAL, ...(c.personal_scale || {}) }
        const accKey = r => (r.quota_slot ? String(r.quota_slot) : (r.is_in_pattern ? 'on' : 'off'))
        const accLabel = r => (r.quota_slot ? quotas.find(q => q.slot === r.quota_slot)?.name : (r.is_in_pattern ? cx.accOn : cx.accOff))
        return (
          <div className="collector-card" key={key}>
            <div className="collector-header">
              <div className="collector-title">
                <div className="collector-identity">
                  <span className="collector-clan-name">{c.clan}</span>
                  <span className="collector-kingdom-tag">{c.kingdom}</span>
                </div>
              </div>
              <div className="collector-links">
                <span className="public-season-badge">{cx.viewerBadge}</span>
                <a href={c.public_url} target="_blank" rel="noreferrer" className="chest-pill-btn chest-pill-btn--primary"
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 8, textDecoration: 'none', marginTop: 8 }}>
                  🔗 {cx.publicLink}
                </a>
              </div>
            </div>

            <div className="mode-switch" role="tablist">
              {[['chests', cx.modeClanTitle, cx.modeClanSub], ['mixer', cx.modePersonalTitle, cx.modePersonalSub]].map(([id, title, sub]) => (
                <button key={id} type="button" role="tab" aria-selected={tab === id}
                  className={`mode-btn mode-btn--${id === 'chests' ? 'general' : 'personal'} ${tab === id ? 'mode-btn--active' : ''}`}
                  onClick={() => setTabByClan(prev => ({ ...prev, [key]: id }))}>
                  <span className="mode-btn-title">{title}</span>
                  <span className="mode-btn-sub">{sub}</span>
                </button>
              ))}
            </div>

            <fieldset disabled style={VIEW_FIELDSET}>
              {tab === 'chests' && (
                <div className="norm-panel norm-panel--general">
                  <div className="norm-panel-head"><b>{cx.modeClanTitle}</b><span>{cx.modeClanInfo}</span></div>
                  <QuotaEditor quotas={quotas} personal={personal} cx={cx} onChange={NOOP} onPersonal={NOOP} />
                  <div style={{ overflowX: 'auto', marginTop: 12 }}>
                    <table className="chest-table">
                      <thead>
                        <tr><th style={{ minWidth: 240 }}>{cx.catalogCol}</th><th style={{ minWidth: 70 }}>{cx.pointsCol}</th><th style={{ minWidth: 170 }}>{cx.accountingCol}</th></tr>
                      </thead>
                      <tbody>
                        {accountingOrder(c.rows, 'asc', 'default').map(i => c.rows[i]).map(r => (
                          <tr key={r.catalog_id}>
                            <td translate="no" className="notranslate"
                                style={{ color: groupColor(r.catalog_id, r.quota_slot) || undefined, fontWeight: chestGroup(r.catalog_id, r.quota_slot) ? 600 : undefined }}>{r.custom_name || r.catalog_id}</td>
                            <td>{r.points}</td>
                            <td>
                              <span style={{ display: 'inline-block', padding: '3px 10px', borderRadius: 6, border: '1px solid var(--outline)',
                                             fontWeight: 600, ...ACCOUNTING_BG[accKey(r)] }}>{accLabel(r)}</span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {tab === 'mixer' && (
                <div className="norm-panel norm-panel--personal">
                  <div className="norm-panel-head"><b>{cx.modePersonalTitle}</b><span>{cx.modePersonalInfo}</span></div>
                  <MixerTab lang={lang}
                    personal={personal} onPersonal={NOOP}
                    quotas={quotas} onQuotas={NOOP}
                    types={mixerTypes(c.rows)}
                    allChestTypes={allChestTypes(c.rows, c.catalog_options)}
                    clanPresets={null}
                    dirty={false}
                    onAddChest={null}
                    quotaEditor={<QuotaEditor inMixer quotas={quotas} personal={personal} cx={cx} onChange={NOOP} onPersonal={NOOP} />}
                    onSave={NOOP} />
                </div>
              )}
            </fieldset>
          </div>
        )
      })}
    </div>
  )
}

export default function ChestsPage() {
  const [collectors, setCollectors] = useState(null)
  // Свёрнутые ростеры (стрелка в шапке): остаётся полоса с названием клана. Только удобство просмотра, хранится в браузере.
  const [collapsedByCollector, setCollapsedByCollector] = useState(() => {
    try { return JSON.parse(localStorage.getItem('chest_collapsed_rosters') || '{}') } catch { return {} }
  })
  const toggleCollapsed = slug => setCollapsedByCollector(prev => {
    const next = { ...prev, [slug]: !prev[slug] }
    try { localStorage.setItem('chest_collapsed_rosters', JSON.stringify(next)) } catch { /* приватный режим */ }
    return next
  })
  const [rowsByCollector, setRowsByCollector] = useState({})
  const [playerRowsByCollector, setPlayerRowsByCollector] = useState({})
  const [namePoolByCollector, setNamePoolByCollector] = useState({})
  const [activeTabByCollector, setActiveTabByCollector] = useState({})
  const [seasonByCollector, setSeasonByCollector] = useState({})
  // подпись сохранённых настроек пульта — по ней видно, есть ли несохранённые изменения
  const [savedSigByCollector, setSavedSigByCollector] = useState({})
  const [pultRowsDirty, setPultRowsDirty] = useState({}) // сундуки, добавленные из пульта и ещё не отправленные на сервер
  const [msg, setMsg] = useState('')
  const [loadError, setLoadError] = useState('')
  const [claimCode, setClaimCode] = useState('')
  const [inviteCodeByCollector, setInviteCodeByCollector] = useState({})
  const [joinNick, setJoinNick] = useState('')
  const [confirmRemoveManager, setConfirmRemoveManager] = useState({})
  const [presets, setPresets] = useState(null)
  const [fullPresets, setFullPresets] = useState(null) // пресеты учёта целиком: общие + свои
  const [presetChoiceByCollector, setPresetChoiceByCollector] = useState({})
  const [historyByCollector, setHistoryByCollector] = useState({})
  const [seasonDetailByCollector, setSeasonDetailByCollector] = useState({})
  const [confirmCloseByCollector, setConfirmCloseByCollector] = useState({})
  const [confirmDeleteByCollector, setConfirmDeleteByCollector] = useState({})
  const [leaderByCollector, setLeaderByCollector] = useState({})
  const [leaderExcludedByCollector, setLeaderExcludedByCollector] = useState({})
  const [sortByCollector, setSortByCollector] = useState({})
  // Сортировка ростера по «Учёту» — снимок порядка на момент клика: при живой сортировке
  // строка уезжала бы из-под руки, как только ей поменяли учёт.
  const [accSortByCollector, setAccSortByCollector] = useState({})
  const { lang } = useLang()
  const D = lang === 'ru' ? D_RU : D_EN
  const cx = D.chests
  useMeta({
    title: lang === 'ru' ? 'Total Hunter — Сундуки' : 'Total Hunter — Chests',
    description: lang === 'ru' ? 'Настройка сундуков клана.' : 'Configure your clan chests.',
  })

  async function refresh() {
    try {
      const data = await api.dashboardChests()
      setCollectors(data.collectors)
      if (data.my_nick) setJoinNick(prev => prev || data.my_nick)
      const nextRows = {}
      const nextPlayerRows = {}
      const nextSeason = {}
      const nextLeader = {}
      const nextLeaderExcluded = {}
      for (const c of data.collectors) {
        nextRows[c.slug] = c.rows
        nextPlayerRows[c.slug] = c.player_alias_rows.map(r => {
          const { g, s, m } = parseTroop(r.troop_level)
          return { ...r, troop_g: g, troop_s: s, troop_m: m, hero_level: r.hero_level ?? '' }
        })
        nextSeason[c.slug] = {
          timezone_offset_minutes: c.timezone_offset_minutes,
          period_start: c.period_start ? c.period_start.slice(0, 16) : '',
          period_end: c.period_end ? c.period_end.slice(0, 16) : '',
          target_points: c.target_points,
          // две квоты всегда: недостающую подставляем со стандартным названием (persisted —
          // уже была на сервере; новая уходит на сервер, только если её реально используют)
          quotas: [1, 2].map(slot => {
            const q = (c.quotas || []).find(x => x.slot === slot)
            const d = DEFAULT_QUOTAS[slot - 1]
            return q ? { slot, name: q.name, target: q.target ?? '', mode: q.mode || 'fixed', persisted: true,
                         ...(q.emc ? { emc: q.emc } : {}) } : { ...d }
          }),
          personal: { ...DEFAULT_PERSONAL, ...(c.personal_scale || {}) },
        }
        nextLeader[c.slug] = c.leader_canonical_name || null
        nextLeaderExcluded[c.slug] = c.leader_excluded_catalog_ids || []
      }
      setRowsByCollector(nextRows)
      // После сохранения сервер отдаёт строки заново — пересобрать снимок, иначе индексы устареют
      setAccSortByCollector(prev => {
        const next = {}
        for (const [slug, s] of Object.entries(prev)) {
          if (s && nextRows[slug]) next[slug] = { key: s.key, dir: s.dir, order: accountingOrder(nextRows[slug], s.dir, s.key) }
        }
        // первая загрузка клана: порядок по умолчанию (снимок — строки не прыгают при правке учёта)
        for (const slug of Object.keys(nextRows)) {
          if (!next[slug]) next[slug] = { key: 'default', dir: 'asc', order: accountingOrder(nextRows[slug], 'asc', 'default') }
        }
        return next
      })
      setPlayerRowsByCollector(nextPlayerRows)
      // пул правильных имён для подсказок — не критичен, ошибка не должна ломать кабинет
      for (const c of data.collectors) {
        api.dashboardChestsNamePool(c.slug)
          .then(p => setNamePoolByCollector(prev => ({ ...prev, [c.slug]: p.names || [] })))
          .catch(() => {})
      }
      setSeasonByCollector(nextSeason)
      setSavedSigByCollector(Object.fromEntries(Object.entries(nextSeason).map(([k, v]) => [k, mixerSig(v)])))
      setLeaderByCollector(nextLeader)
      setLeaderExcludedByCollector(nextLeaderExcluded)
    } catch (e) {
      setLoadError(e.message || 'failed to load')
    }
  }
  useEffect(() => { refresh() }, [])
  useEffect(() => { api.dashboardChestsPresets().then(setPresets).catch(() => {}) }, [])
  const refreshFullPresets = () => api.chestPresetList().then(setFullPresets).catch(() => {})
  useEffect(() => { refreshFullPresets() }, [])

  // Есть ли в кабинете клана правки учёта, ещё не отправленные на сервер
  function hasUnsavedAccounting(collector) {
    const s = seasonByCollector[collector.slug]
    return rowsByCollector[collector.slug] !== collector.rows
      || mixerSig(s) !== savedSigByCollector[collector.slug]
      || String(s?.target_points ?? '') !== String(collector.target_points ?? '')
  }

  function activeTab(slug) { return activeTabByCollector[slug] || 'chests' }
  function setTab(slug, tab) {
    setActiveTabByCollector(prev => ({ ...prev, [slug]: tab }))
  }

  function updateRow(slug, index, field, value) {
    setRowsByCollector(prev => {
      const rows = [...prev[slug]]
      rows[index] = { ...rows[index], [field]: value }
      return { ...prev, [slug]: rows }
    })
  }

  function addRow(slug) {
    setRowsByCollector(prev => ({
      ...prev,
      [slug]: [...prev[slug], { raw_type: null, catalog_id: null, custom_name: null,
                                points: 0, is_in_pattern: false, quota_slot: null }],
    }))
  }

  function loadPreset(slug, presetName) {
    const preset = presets?.[presetName]
    if (!preset) return
    setRowsByCollector(prev => {
      const rows = [...(prev[slug] || [])]
      for (const item of preset) {
        const idx = rows.findIndex(r => r.catalog_id === item.catalog_id)
        // Пресет — только шаблон (владелец 2026-09-26): у существующих строк меняет очки,
        // «Учёт» не трогает; новые строки ставит «В учёте».
        if (idx >= 0) {
          rows[idx] = { ...rows[idx], points: item.points }
        } else {
          rows.push({ raw_type: null, catalog_id: item.catalog_id, custom_name: null,
                     points: item.points, is_in_pattern: true, quota_slot: null })
        }
      }
      return { ...prev, [slug]: rows }
    })
    setMsg(cx.presetLoaded)
  }

  // Добавление сундука из пульта (владелец 2026-10-26): строка учёта появляется сразу, на сервер уходит вместе с «Сохранить настройки»
  function addChestFromPult(slug, tab, catalogId, points) {
    setRowsByCollector(prev => {
      const rows = [...(prev[slug] || [])]
      const idx = rows.findIndex(r => r.catalog_id === catalogId)
      const slot = tab === 'emc' ? 2 : null
      if (idx >= 0) rows[idx] = { ...rows[idx], is_in_pattern: true, quota_slot: slot }
      else rows.push({ raw_type: null, catalog_id: catalogId, custom_name: null, points, is_in_pattern: true, quota_slot: slot })
      return { ...prev, [slug]: rows }
    })
    setPultRowsDirty(prev => ({ ...prev, [slug]: true }))
  }

  async function savePult(slug, personalOverride) {
    if (pultRowsDirty[slug]) {
      try {
        await api.dashboardChestsSave(slug, expandChestRows(rowsByCollector[slug]))
        setPultRowsDirty(prev => ({ ...prev, [slug]: false }))
      } catch (e) { setMsg(e.message); return }
    }
    await saveSeason(slug, undefined, personalOverride)
  }

  async function save(slug) {
    try {
      await api.dashboardChestsSave(slug, expandChestRows(rowsByCollector[slug]))
      setMsg(cx.saved)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  // Звание, состав и уровень Героя — свойства игрока (одно правильное имя), а не строки: когда несколько сырых
  // написаний исправлены на одно имя (N A G L Y I), правка на любой строке сразу ложится на все строки группы.
  const PROFILE_FIELDS = ['rank', 'troop_g', 'troop_s', 'troop_m', 'hero_level']
  function updatePlayerRow(slug, index, field, value) {
    setPlayerRowsByCollector(prev => {
      const rows = [...prev[slug]]
      rows[index] = { ...rows[index], [field]: value }
      const name = (rows[index].canonical_name || '').trim()
      if (name && PROFILE_FIELDS.includes(field)) {
        rows.forEach((r, i) => {
          if (i !== index && (r.canonical_name || '').trim() === name) rows[i] = { ...r, [field]: value }
        })
      }
      return { ...prev, [slug]: rows }
    })
  }

  // Строку присоединили к уже существующему имени (закончили ввод или выбрали из подсказок): берём данные
  // игрока у тех, кто под этим именем уже есть; если у них пусто, а у этой строки введено — раздаём группе.
  // Не на каждую букву: иначе посреди набора совпадение с чужим коротким именем подтянуло бы чужие данные.
  function mergeByName(slug, index) {
    setPlayerRowsByCollector(prev => {
      const rows = [...prev[slug]]
      const me = rows[index]
      const name = ((me && me.canonical_name) || '').trim()
      if (!name) return prev
      const others = rows.map((_, i) => i).filter(i => i !== index && (rows[i].canonical_name || '').trim() === name)
      if (!others.length) return prev
      const filled = (r) => PROFILE_FIELDS.some(f => r[f])
      const donor = others.map(i => rows[i]).find(filled)
      if (donor) {
        rows[index] = { ...me, ...Object.fromEntries(PROFILE_FIELDS.map(f => [f, donor[f] ?? ''])) }
      } else if (filled(me)) {
        const copy = Object.fromEntries(PROFILE_FIELDS.map(f => [f, me[f] ?? '']))
        others.forEach(i => { rows[i] = { ...rows[i], ...copy } })
      } else {
        return prev
      }
      return { ...prev, [slug]: rows }
    })
  }

  function toggleSort(slug, field) {
    setSortByCollector(prev => {
      const cur = prev[slug] || { field: 'name', dir: 'asc' }
      return { ...prev, [slug]: { field, dir: cur.field === field && cur.dir === 'asc' ? 'desc' : 'asc' } }
    })
  }

  function toggleAccSort(slug, key = 'acc') {
    setAccSortByCollector(prev => {
      const cur = prev[slug]
      const dir = cur?.key === key && cur.dir === 'asc' ? 'desc' : 'asc'
      return { ...prev, [slug]: { key, dir, order: accountingOrder(rowsByCollector[slug] || [], dir, key) } }
    })
  }

  const accArrow = (slug, key) => {
    const s = accSortByCollector[slug]
    return s?.key === key ? (s.dir === 'asc' ? ' ↑' : ' ↓') : ''
  }

  // Индексы строк в порядке снимка; строки, добавленные после клика, — в конец
  function accSortedIndices(slug) {
    const rows = rowsByCollector[slug] || []
    const order = accSortByCollector[slug]?.order
    if (!order) return rows.map((_, i) => i)
    const seen = new Set()
    const out = order.filter(i => i < rows.length && !seen.has(i) && seen.add(i))
    for (let i = 0; i < rows.length; i++) if (!seen.has(i)) out.push(i)
    return out
  }

  function addPlayerRow(slug) {
    setPlayerRowsByCollector(prev => ({
      ...prev,
      [slug]: [...prev[slug], { raw_name: '', canonical_name: '' }],
    }))
  }

  // «Скрыть из учёта»: сервер хранит список скрытых канонических имён, сундуки не удаляются.
  // Строки убираем локально, не перечитывая данные, — чтобы не потерять несохранённые правки в таблице.
  async function hidePlayer(slug, name) {
    if (!name || !window.confirm(cx.hideConfirm.replace('{name}', name))) return
    try {
      const res = await api.dashboardChestsPlayerHide(slug, name, true)
      setPlayerRowsByCollector(prev => ({
        ...prev, [slug]: (prev[slug] || []).filter(r => (r.canonical_name || r.raw_name) !== name),
      }))
      setCollectors(prev => prev.map(c => (c.slug === slug ? { ...c, hidden_players: res.hidden_players } : c)))
      setMsg(cx.playerHidden)
    } catch (e) { setMsg(e.message) }
  }

  async function restorePlayer(slug, name) {
    try {
      await api.dashboardChestsPlayerHide(slug, name, false)
      setMsg(cx.playerRestored)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  // Повторные клики по «Сохранить имена», пока запрос в пути, игнорируются (вчера три быстрых клика дали три
  // одновременных запроса и 500 на последнем). Кнопки на это время неактивны.
  const nameSaveGuard = useRef(createKeyedGuard()).current
  const [savingNames, setSavingNames] = useState({})

  async function savePlayerAliases(slug) {
    await nameSaveGuard.run(slug, async () => {
      setSavingNames(prev => ({ ...prev, [slug]: true }))
      try { await doSavePlayerAliases(slug) } finally {
        setSavingNames(prev => ({ ...prev, [slug]: false }))
      }
    })
  }

  async function doSavePlayerAliases(slug) {
    try {
      await api.dashboardChestsPlayerAliases(slug, expandAliasRows(playerRowsByCollector[slug]))
      // Save rank + troop_level profiles in the same action
      const profileRows = (playerRowsByCollector[slug] || [])
        .filter(r => (r.canonical_name || r.raw_name || '').trim())
        .map(r => ({
          canonical_name: r.canonical_name || r.raw_name,
          rank: r.rank || null,
          troop_level: r.troop_g && r.troop_s && r.troop_m
              ? `G${r.troop_g} S${r.troop_s} M${r.troop_m}`
              : null,
          // сохранение профилей — полная замена: без поля уровень Героя затрётся
          hero_level: Number(r.hero_level) || null,
        }))
      await api.dashboardChestsPlayerProfiles(slug, profileRows)
      // «Лидер» и исключённые сундуки — настройка хозяина; руководителю сервер ответит 403
      if (isOwner(slug)) await api.dashboardChestsLeader(slug, {
        leader_canonical_name: leaderByCollector[slug] || null,
        leader_excluded_catalog_ids: leaderExcludedByCollector[slug] || [],
      })
      setMsg(cx.saved)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  function updateSeasonField(slug, field, value) {
    setSeasonByCollector(prev => ({
      ...prev,
      [slug]: { ...prev[slug], [field]: value },
    }))
  }

  async function saveSeason(slug, quotasOverride, personalOverride) {
    const s = seasonByCollector[slug]
    const payload = {
      timezone_offset_minutes: s.timezone_offset_minutes === '' || s.timezone_offset_minutes == null
        ? null : Number(s.timezone_offset_minutes),
      period_start: s.period_start ? s.period_start + ':00' : null,
      period_end: s.period_end ? s.period_end + ':00' : null,
      target_points: s.target_points === '' || s.target_points == null ? null : Number(s.target_points),
      // квота уходит на сервер, если у неё есть цель/тумблер/сундуки или она там уже была
      quotas: (quotasOverride || s.quotas || [])
        .filter(q => (q.name || '').trim() && (q.persisted || (q.target !== '' && q.target != null)
          || (s.personal || {})[q.slot === 1 ? 'crypts' : 'emc']
          || (rowsByCollector[slug] || []).some(r => r.quota_slot === q.slot)))
        .map(q => ({ slot: q.slot, name: q.name.trim(),
                     target: q.target === '' || q.target == null ? null : Number(q.target),
                     mode: q.mode || 'fixed',
                     ...(q.emc ? { emc: q.emc } : {}) })),
      personal: { ...DEFAULT_PERSONAL, ...(personalOverride || s.personal || {}) },
    }
    try {
      await api.dashboardChestsSeason(slug, payload)
      setMsg(cx.saved)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  // Руководители (2026-09-27): хозяин всегда один; руководитель помогает вести его ростер
  const isOwner = slug => (collectors.find(c => c.slug === slug)?.role ?? 'owner') === 'owner'

  async function inviteManager(slug) {
    try {
      const res = await api.dashboardChestsManagerInvite(slug)
      setInviteCodeByCollector(prev => ({ ...prev, [slug]: res.code }))
    } catch (e) { setMsg(e.message) }
  }

  async function joinAsManager() {
    try {
      await api.dashboardChestsManagerJoin(claimCode.trim(), joinNick.trim())
      setClaimCode('')
      setMsg(cx.managerJoined)
      await refresh()
    } catch (e) {
      setMsg(String(e.message || '').includes('nick_required') ? cx.nickRequired : cx.managerJoinError)
    }
  }

  async function removeManager(slug, userId) {
    try {
      await api.dashboardChestsManagerRemove(slug, userId)
      setConfirmRemoveManager(prev => ({ ...prev, [`${slug}:${userId}`]: false }))
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  async function leaveManagers(slug) {
    try {
      await api.dashboardChestsManagerLeave(slug)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  async function changeLanguage(slug, language) {
    await api.dashboardChestsLang(slug, language)
    await refresh()
  }

  async function loadHistory(slug) {
    if (historyByCollector[slug]) return
    const data = await api.dashboardChestsHistory(slug)
    setHistoryByCollector(prev => ({ ...prev, [slug]: data.seasons }))
  }

  async function loadSeasonDetail(slug, seasonId) {
    const data = await api.dashboardChestsHistoryDetail(slug, seasonId)
    setSeasonDetailByCollector(prev => ({ ...prev, [slug]: { seasonId, data } }))
  }

  async function closeSeason(slug) {
    try {
      await api.dashboardChestsCloseSeason(slug)
      setConfirmCloseByCollector(prev => ({ ...prev, [slug]: false }))
      setMsg(cx.saved)
      await refresh()
    } catch (e) { setMsg(e.message) }
  }

  if (loadError) return <div className="page-content text-muted">{loadError}</div>
  if (!collectors) return <div className="page-content text-muted">...</div>

  return (
    <div className="page-content" style={{ maxWidth: 1600 }}>
<h2 style={{ marginBottom: 24 }}>{cx.title}</h2>
      <ChestGuide />
      {/* Мини-таблица значений «Учёта» — одна над всеми ростерами (владелец 2026-09-26) */}
      <div style={{ marginBottom: 24, padding: '12px 16px', borderRadius: 12, background: 'var(--card)',
                    border: '1px solid var(--outline)' }}>
        <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 8 }}>{cx.accLegendTitle}</div>
        <table style={{ borderCollapse: 'collapse', fontSize: 15 }}>
          <tbody>
            {[['off', cx.accOff, cx.accLegendOff], ['on', cx.accOn, cx.accLegendOn],
              ['1', cx.accLegendQuotaName, cx.accLegendQuota]].map(([k, name, desc]) => (
              <tr key={k}>
                <td style={{ padding: '6px 12px 6px 0', whiteSpace: 'nowrap', verticalAlign: 'top' }}>
                  <span style={{ display: 'inline-block', padding: '3px 10px', borderRadius: 6,
                                 border: '1px solid var(--outline)', fontWeight: 600, ...ACCOUNTING_BG[k] }}>{name}</span>
                </td>
                <td style={{ padding: '6px 0', color: 'var(--on-surface2)', lineHeight: 1.5 }}>{desc}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="card" style={{ marginBottom: 24, maxWidth: 520, borderRadius: 16 }}>
        <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 4 }}>{cx.managerJoinTitle}</div>
        <div style={{ fontSize: 15, color: 'var(--on-surface2)', marginBottom: 10, lineHeight: 1.55, whiteSpace: 'pre-line' }}>{cx.managerJoinHint}</div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <input
            className="input-dark"
            value={joinNick}
            maxLength={32}
            translate="no"
            onChange={e => setJoinNick(e.target.value)}
            placeholder={cx.managerJoinNickPlaceholder}
            style={{ flex: '1 1 160px' }}
          />
          <input
            className="input-dark"
            value={claimCode}
            onChange={e => setClaimCode(e.target.value)}
            placeholder={cx.claimPlaceholder}
            style={{ flex: '1 1 180px' }}
          />
          <button className="chest-pill-btn chest-pill-btn--primary" onClick={joinAsManager}
            disabled={!claimCode.trim()}>{cx.claimBtn}</button>
        </div>
      </div>

      {collectors.length === 0 && <div className="text-muted" style={{ marginTop: 12 }}>{cx.noCollectors}</div>}

      {collectors.map(collector => (
        <div className={`collector-card${collapsedByCollector[collector.slug] ? ' collector-card--collapsed' : ''}`} key={collector.slug}>
          {/* Header: identity left | links + destructive/transfer actions right */}
          <div className="collector-header">
            <div className="collector-title">
              <button type="button" className="collector-toggle" aria-expanded={!collapsedByCollector[collector.slug]}
                title={collapsedByCollector[collector.slug] ? cx.expandRoster : cx.collapseRoster}
                aria-label={collapsedByCollector[collector.slug] ? cx.expandRoster : cx.collapseRoster}
                onClick={() => toggleCollapsed(collector.slug)}>▾</button>
              <div className="collector-identity" onClick={() => toggleCollapsed(collector.slug)} style={{ cursor: 'pointer' }}>
                <span className="collector-clan-name">{collector.clan}</span>
                <span className="collector-kingdom-tag">{collector.kingdom}</span>
              </div>
            </div>

            <div className="collector-links">
              <a
                href={collector.public_url}
                target="_blank" rel="noreferrer"
                className="chest-pill-btn chest-pill-btn--primary"
                style={{ display: 'inline-flex', alignItems: 'center', gap: 8, textDecoration: 'none' }}
              >
                🔗 {cx.publicLink}
              </a>
              {/* Под кнопкой — та же читаемая ссылка (/c/229/feniks), а не служебная
                  /chests/{случайный id}: её владелец видел как «каракули» (2026-09-26). */}
              {collector.public_url && (
                <a href={collector.public_url} target="_blank" rel="noreferrer"
                  translate="no" className="notranslate"
                  style={{ fontSize: 13, color: '#60A5FA', marginTop: 6, display: 'block', wordBreak: 'break-all' }}>
                  {collector.public_url.replace('https://', '')}
                </a>
              )}
              {/* Вторая ссылка — тот же путь на нейтральном домене без упоминания сервиса */}
              {collector.public_url && (
                <>
                  <a href={neutralUrl(collector.public_url)} target="_blank" rel="noreferrer"
                    className="chest-pill-btn"
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 8, textDecoration: 'none', marginTop: 10 }}>
                    🔗 {cx.publicLinkNeutral}
                  </a>
                  <a href={neutralUrl(collector.public_url)} target="_blank" rel="noreferrer"
                    translate="no" className="notranslate"
                    style={{ fontSize: 13, color: '#60A5FA', marginTop: 6, display: 'block', wordBreak: 'break-all' }}>
                    {neutralUrl(collector.public_url).replace('https://', '')}
                  </a>
                </>
              )}

              <div className="collector-actions-row" style={{ marginTop: 8 }}>
                {cx.language}
                <select
                  className="input-dark"
                  style={{ width: 'auto' }}
                  value={collector.language || ''}
                  onChange={e => changeLanguage(collector.slug, e.target.value)}
                >
                  <option value="ru">ru</option>
                  <option value="en">en</option>
                </select>
                {collector.role === 'manager' ? (
                  <button className="chest-pill-btn chest-pill-btn--sm" onClick={() => leaveManagers(collector.slug)}>
                    {cx.managerLeave}
                  </button>
                ) : (
                  <button className="chest-pill-btn chest-pill-btn--sm" onClick={() => inviteManager(collector.slug)}>
                    👥 {cx.generateToken}
                  </button>
                )}
              </div>
            </div>
          </div>

          {collector.role === 'manager' && (
            <div className="chest-season-card" style={{ fontSize: 15, marginBottom: 12 }}>
              👥 {cx.managerYouAre} <b translate="no" className="notranslate">{collector.owner_label || cx.nickMissing}</b>.
              <span style={{ color: 'var(--on-surface2)' }}> {cx.managerOwnerOnlyNote}</span>
            </div>
          )}

          {collector.role !== 'manager' && (inviteCodeByCollector[collector.slug] || (collector.managers || []).length > 0) && (
            <div className="chest-season-card" style={{ marginBottom: 12 }}>
              <div className="season-subtitle">{cx.managersTitle}</div>
              {inviteCodeByCollector[collector.slug] && (
                <div style={{ marginBottom: 10, fontSize: 15 }}>
                  {cx.managerCodeLabel}{' '}
                  <code translate="no" className="notranslate" style={{ fontSize: 16, userSelect: 'all',
                    padding: '2px 8px', border: '1px solid var(--outline)', borderRadius: 6 }}>
                    {inviteCodeByCollector[collector.slug]}
                  </code>
                  <div style={{ fontSize: 14, color: 'var(--on-surface2)', marginTop: 6 }}>{cx.managerCodeHint}</div>
                </div>
              )}
              {(collector.managers || []).map(m => {
                const key = `${collector.slug}:${m.user_id}`
                return (
                  <div key={m.user_id} style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '4px 0', fontSize: 15 }}>
                    <span translate="no" className="notranslate">{m.nick || cx.nickMissing}</span>
                    {confirmRemoveManager[key] ? (
                      <>
                        <span style={{ fontSize: 14, color: '#F87171', marginLeft: 'auto' }}>{cx.managerRemoveConfirm}</span>
                        <button className="chest-pill-btn chest-pill-btn--sm chest-pill-btn--solid-danger"
                          onClick={() => removeManager(collector.slug, m.user_id)}>{cx.managerRemoveYes}</button>
                        <button className="chest-pill-btn chest-pill-btn--sm"
                          onClick={() => setConfirmRemoveManager(prev => ({ ...prev, [key]: false }))}>{cx.closeSeasonNo}</button>
                      </>
                    ) : (
                      <button className="chest-pill-btn chest-pill-btn--sm chest-pill-btn--danger" style={{ marginLeft: 'auto' }}
                        onClick={() => setConfirmRemoveManager(prev => ({ ...prev, [key]: true }))}>{cx.managerRemove}</button>
                    )}
                  </div>
                )
              })}
            </div>
          )}

          {/* Сезон: поля в одну строку, квоты рядом, одна кнопка «Сохранить сезон» (владелец 2026-09-26).
              Сезон и его квоты — только хозяину ростера (руководители 2026-09-27). */}
          {collector.role !== 'manager' && <div className="chest-season-card">
            <div className="season-subtitle">{cx.seasonTitle}</div>
            <div className="season-fields">
              <label className="season-field">
                <span>{cx.timezoneLabel}</span>
                <select
                  className="input-dark"
                  value={seasonByCollector[collector.slug]?.timezone_offset_minutes ?? ''}
                  onChange={e => updateSeasonField(collector.slug, 'timezone_offset_minutes', e.target.value)}
                >
                  <option value="">—</option>
                  {[-720, -660, -600, -540, -480, -420, -360, -300, -240, -210, -180, -120, -60, 0,
                    60, 120, 180, 210, 240, 270, 300, 330, 345, 360, 390, 420, 480, 540, 570, 600,
                    630, 660, 720, 765, 780, 840].map(m => (
                    <option key={m} value={m}>
                      UTC{m >= 0 ? '+' : '-'}{String(Math.floor(Math.abs(m) / 60)).padStart(2, '0')}:{String(Math.abs(m) % 60).padStart(2, '0')}
                    </option>
                  ))}
                </select>
              </label>
              <label className="season-field">
                <span>{cx.periodStartLabel}</span>
                <input className="input-dark" type="datetime-local"
                  value={seasonByCollector[collector.slug]?.period_start || ''}
                  onChange={e => updateSeasonField(collector.slug, 'period_start', e.target.value)}
                />
              </label>
              <label className="season-field">
                <span>{cx.periodEndLabel}</span>
                <input className="input-dark" type="datetime-local"
                  value={seasonByCollector[collector.slug]?.period_end || ''}
                  onChange={e => updateSeasonField(collector.slug, 'period_end', e.target.value)}
                />
              </label>
              <label className="season-field">
                <span>{cx.targetPointsLabel}</span>
                <input className="input-dark" type="number"
                  value={seasonByCollector[collector.slug]?.target_points ?? ''}
                  onChange={e => updateSeasonField(collector.slug, 'target_points', e.target.value)}
                />
              </label>
            </div>
            <QuotaEditor
              quotas={seasonByCollector[collector.slug]?.quotas || DEFAULT_QUOTAS}
              personal={seasonByCollector[collector.slug]?.personal || DEFAULT_PERSONAL}
              cx={cx}
              onChange={q => updateSeasonField(collector.slug, 'quotas', q)}
              onPersonal={p => updateSeasonField(collector.slug, 'personal', p)}
              onOpenEmc={() => setTab(collector.slug, 'mixer')}
            />
            <div className="season-actions">
              <button className="chest-pill-btn chest-pill-btn--green" onClick={() => saveSeason(collector.slug)}>
                {cx.saveSeason}
              </button>
              {collector.period_end && (
                confirmCloseByCollector[collector.slug] ? (
                  <>
                    <span style={{ fontSize: 14, color: '#F87171', marginLeft: 'auto' }}>{cx.closeSeasonConfirmText}</span>
                    <button className="chest-pill-btn chest-pill-btn--solid-danger"
                      onClick={() => closeSeason(collector.slug)}
                    >{cx.closeSeasonYes}</button>
                    <button className="chest-pill-btn"
                      onClick={() => setConfirmCloseByCollector(prev => ({ ...prev, [collector.slug]: false }))}
                    >{cx.closeSeasonNo}</button>
                  </>
                ) : (
                  <button
                    className="chest-pill-btn chest-pill-btn--danger"
                    style={{ marginLeft: 'auto' }}
                    onClick={() => setConfirmCloseByCollector(prev => ({ ...prev, [collector.slug]: true }))}
                  >{cx.closeSeasonBtn}</button>
                )
              )}
            </div>
          </div>}

          {collector.role !== 'manager' && (
            <ChestPresetBar slug={collector.slug} clan={collector.clan} cx={cx} list={fullPresets}
              dirty={hasUnsavedAccounting(collector)} onListChange={refreshFullPresets}
              onLoaded={async () => {
                setPultRowsDirty(prev => ({ ...prev, [collector.slug]: false }))
                await refresh()
              }} />
          )}

          {/* Два способа настроить нормы — переключатель; «Игроки» и «История» — отдельные вкладки ниже (владелец 2026-10-23) */}
          <div className="mode-switch" role="tablist">
            {[['chests', cx.modeClanTitle, cx.modeClanSub], ['mixer', cx.modePersonalTitle, cx.modePersonalSub]].map(([id, title, sub]) => (
              <button key={id} type="button" role="tab" aria-selected={activeTab(collector.slug) === id}
                className={`mode-btn mode-btn--${id === 'chests' ? 'general' : 'personal'} ${activeTab(collector.slug) === id ? 'mode-btn--active' : ''}`}
                onClick={() => setTab(collector.slug, id)}>
                <span className="mode-btn-title">{title}</span>
                <span className="mode-btn-sub">{sub}</span>
              </button>
            ))}
          </div>
          <div className="chest-tabs chest-tabs--center">
            <button className={`chest-tab ${activeTab(collector.slug) === 'players' ? 'chest-tab--active' : ''}`}
              onClick={() => setTab(collector.slug, 'players')}>{cx.playersTab}</button>
            <button className={`chest-tab ${activeTab(collector.slug) === 'history' ? 'chest-tab--active' : ''}`}
              onClick={() => setTab(collector.slug, 'history')}>{cx.historyTab}</button>
          </div>

          {activeTab(collector.slug) === 'chests' && (
            <div className="norm-panel norm-panel--general">
              <div className="norm-panel-head"><b>{cx.modeClanTitle}</b><span>{cx.modeClanInfo}</span></div>
              {/* Presets + Save + Итого in one row */}
              <div style={{ marginBottom: 12, display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                {presets && Object.keys(presets).length > 0 && (
                  <>
                    <select
                      className="input-dark"
                      style={{ width: 'auto' }}
                      value={presetChoiceByCollector[collector.slug] || Object.keys(presets)[0]}
                      onChange={e => setPresetChoiceByCollector(prev => ({ ...prev, [collector.slug]: e.target.value }))}
                    >
                      {Object.keys(presets).map(name => <option key={name} value={name}>{name}</option>)}
                    </select>
                    <button className="chest-pill-btn chest-pill-btn--sm"
                      onClick={() => loadPreset(collector.slug, presetChoiceByCollector[collector.slug] || Object.keys(presets)[0])}
                    >{cx.loadPresetBtn}</button>
                  </>
                )}
                <button className="chest-pill-btn chest-pill-btn--primary" onClick={() => save(collector.slug)}>{cx.save}</button>
                <span style={{ fontWeight: 600, marginLeft: 8, color: 'var(--on-surface2)' }}>
                  {cx.grandTotalLabel} {(rowsByCollector[collector.slug] || []).reduce((sum, row) => sum + (row.total_ever ?? 0), 0)}
                </span>
              </div>
              {/* Ростер сундуков сворачивается (владелец 2026-09-26); открыт по умолчанию */}
              <details open className="chest-roster">
              <summary style={{ fontSize: 17, fontWeight: 700, cursor: 'pointer', margin: '4px 0 10px' }}>
                {cx.rosterTitle} ({(rowsByCollector[collector.slug] || []).length})
              </summary>
              <div style={{ overflowX: 'auto' }}>
              <table className="chest-table">
                <thead>
                  <tr>
                    <th style={{ minWidth: 220 }}>{cx.rawCol}</th>
                    <th style={{ minWidth: 240 }}>{cx.catalogCol}</th>
                    <th className="chest-secondary-col" style={{ minWidth: 130 }}>{cx.customNameCol}</th>
                    <th style={{ minWidth: 70, cursor: 'pointer', userSelect: 'none' }}
                        onClick={() => toggleAccSort(collector.slug, 'points')}>
                      {cx.pointsCol}{accArrow(collector.slug, 'points')}
                    </th>
                    <th style={{ minWidth: 170, cursor: 'pointer', userSelect: 'none' }}
                        title={cx.accountingTooltip}
                        onClick={() => toggleAccSort(collector.slug, 'acc')}>
                      {cx.accountingCol}{accArrow(collector.slug, 'acc')}
                    </th>
                    <th style={{ minWidth: 60, cursor: 'pointer', userSelect: 'none' }}
                        onClick={() => toggleAccSort(collector.slug, 'total')}>
                      {cx.totalEverCol}{accArrow(collector.slug, 'total')}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {accSortedIndices(collector.slug).map(i => [rowsByCollector[collector.slug][i], i]).map(([row, i]) => (
                    <tr key={i}>
                      <td style={{ whiteSpace: 'nowrap', color: groupColor(row.catalog_id, row.quota_slot) || undefined, fontWeight: chestGroup(row.catalog_id, row.quota_slot) ? 600 : undefined }}>{row.raw_type || '—'}</td>
                      <td>
                        {row.is_custom ? (
                          <div style={{ display: 'flex', gap: 6 }}>
                            <input className="input-dark" maxLength={60} placeholder={cx.customTypePlaceholder}
                              value={row.catalog_id || ''}
                              onChange={e => updateRow(collector.slug, i, 'catalog_id',
                                e.target.value.replace(/[^A-Za-z0-9 '-]/g, '') || null)} />
                            <button type="button" className="chest-pill-btn chest-pill-btn--sm" title={cx.customTypeBack}
                              onClick={() => setRowsByCollector(prev => ({ ...prev, [collector.slug]: prev[collector.slug]
                                .map((r, j) => (j === i ? { ...r, is_custom: false, catalog_id: null } : r)) }))}>↩</button>
                          </div>
                        ) : (
                          <select
                            className="input-dark"
                            style={groupColor(row.catalog_id, row.quota_slot) ? { color: groupColor(row.catalog_id, row.quota_slot), fontWeight: 600 } : undefined}
                            value={row.catalog_id || ''}
                            onChange={e => {
                              if (e.target.value === CUSTOM_TYPE) {
                                setRowsByCollector(prev => ({ ...prev, [collector.slug]: prev[collector.slug]
                                  .map((r, j) => (j === i ? { ...r, is_custom: true, catalog_id: null } : r)) }))
                              } else {
                                updateRow(collector.slug, i, 'catalog_id', e.target.value || null)
                              }
                            }}
                          >
                            <option value="">{cx.noCatalog}</option>
                            <option value={CUSTOM_TYPE}>{cx.customType}</option>
                            {collector.catalog_options.map(o => (
                              <option key={o.catalog_id} value={o.catalog_id}>{o.label}</option>
                            ))}
                          </select>
                        )}
                      </td>
                      <td className="chest-secondary-col">
                        <input
                          className="input-dark"
                          value={row.custom_name || ''}
                          onChange={e => updateRow(collector.slug, i, 'custom_name', e.target.value || null)}
                        />
                      </td>
                      <td>
                        <input
                          className="input-dark"
                          type="number" min={0} step={1}
                          value={row.points === 0 ? '' : row.points}
                          // только целые: дробное и буквы поле не принимает (раньше parseInt молча отбрасывал дробную часть и менял на 0)
                          onChange={e => { const v = e.target.value; if (v !== '' && !/^\d+$/.test(v)) return; updateRow(collector.slug, i, 'points', v === '' ? 0 : Number(v)) }}
                        />
                      </td>
                      <td>
                        <select
                          className="input-dark chest-acc-select"
                          style={ACCOUNTING_BG[row.quota_slot ? String(row.quota_slot) : (row.is_in_pattern ? 'on' : 'off')]}
                          value={row.quota_slot ? String(row.quota_slot) : (row.is_in_pattern ? 'on' : 'off')}
                          onChange={e => {
                            const v = e.target.value
                            updateRow(collector.slug, i, 'is_in_pattern', v !== 'off')
                            updateRow(collector.slug, i, 'quota_slot', v === 'off' || v === 'on' ? null : Number(v))
                          }}
                        >
                          <option value="off">{cx.accOff}</option>
                          <option value="on">{cx.accOn}</option>
                          {(seasonByCollector[collector.slug]?.quotas || DEFAULT_QUOTAS).map(q => (
                            <option key={q.slot} value={String(q.slot)}>{q.name}</option>
                          ))}
                        </select>
                      </td>
                      <td style={{ textAlign: 'right', color: 'var(--on-surface2)' }}>
                        {row.total_ever ?? 0}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              </div>
              </details>
              <button className="chest-pill-btn" onClick={() => addRow(collector.slug)} style={{ marginTop: 12 }}>
                {cx.addRow}
              </button>
              <button className="chest-pill-btn chest-pill-btn--primary" onClick={() => save(collector.slug)} style={{ marginTop: 12, marginLeft: 8 }}>
                {cx.save}
              </button>
            </div>
          )}

          {activeTab(collector.slug) === 'players' && (() => {
            const sort = sortByCollector[collector.slug] || { field: 'name', dir: 'asc' }
            const sortArrow = (field) => sort.field === field ? (sort.dir === 'asc' ? ' ↑' : ' ↓') : ''
            const sortedRows = (playerRowsByCollector[collector.slug] || [])
              .map((row, origIdx) => ({ row, origIdx }))
              .sort(({ row: a }, { row: b }) => {
                if (sort.field === 'name') {
                  const na = (a.canonical_name || a.raw_name || '').toLowerCase()
                  const nb = (b.canonical_name || b.raw_name || '').toLowerCase()
                  return sort.dir === 'asc' ? na.localeCompare(nb, 'ru') : nb.localeCompare(na, 'ru')
                } else {
                  const ta = (parseInt(a.troop_g)||0) + (parseInt(a.troop_s)||0) + (parseInt(a.troop_m)||0)
                  const tb = (parseInt(b.troop_g)||0) + (parseInt(b.troop_s)||0) + (parseInt(b.troop_m)||0)
                  if (!ta && !tb) return 0
                  if (!ta) return 1
                  if (!tb) return -1
                  return sort.dir === 'asc' ? ta - tb : tb - ta
                }
              })
            return (
            <div className="players-tab" style={{ overflowX: 'auto' }}>
              <button className="chest-pill-btn chest-pill-btn--primary chest-save-float" disabled={!!savingNames[collector.slug]} onClick={() => savePlayerAliases(collector.slug)}>
                {cx.savePlayerAliases}
              </button>
              <div style={{ marginBottom: 8, textAlign: 'right' }}>
                <button className="chest-pill-btn chest-pill-btn--primary" disabled={!!savingNames[collector.slug]} onClick={() => savePlayerAliases(collector.slug)}>
                  {cx.savePlayerAliases}
                </button>
              </div>
              <table className="chest-table">
                <thead>
                  <tr>
                    <th>№</th>
                    <th>{cx.playerRawCol}</th>
                    <th style={{ cursor: 'pointer', userSelect: 'none' }}
                        onClick={() => toggleSort(collector.slug, 'name')}>
                      {cx.playerCanonicalCol}{sortArrow('name')}
                    </th>
                    <th>Звание</th>
                    <th style={{ cursor: 'pointer', userSelect: 'none' }}
                        onClick={() => toggleSort(collector.slug, 'troop')}>
                      Состав{sortArrow('troop')}
                    </th>
                    <th>{cx.heroPlaceholder}</th>
                    <th aria-label={cx.hidePlayer}></th>
                  </tr>
                </thead>
                <tbody>
                  {sortedRows.map(({ row, origIdx }, idx) => (
                    <Fragment key={origIdx}>
                    <tr>
                      <td>{idx + 1}</td>
                      <td>{row.raw_name || '—'}</td>
                      <td style={{ minWidth: 480 }}>
                        {/* Ячейка пополам: слева правильное имя (ввод вручную), справа — зелёный список подсказок */}
                        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                          <input
                            className="input-dark"
                            value={row.canonical_name || ''}
                            style={{ flex: '1 1 0', minWidth: 0 }}
                            onChange={e => updatePlayerRow(collector.slug, origIdx, 'canonical_name', e.target.value)}
                            onBlur={() => mergeByName(collector.slug, origIdx)}
                          />
                          {(() => {
                            const sugg = suggestNames(row.raw_name || row.canonical_name,
                              namePoolByCollector[collector.slug]).filter(n => n !== row.canonical_name)
                            if (!sugg.length) return <div style={{ flex: '1 1 0', minWidth: 0 }} />
                            return (
                              <select className="input-dark name-suggest" value=""
                                style={{ flex: '1 1 0', minWidth: 0 }}
                                aria-label={cx.nameSuggest}
                                onChange={e => {
                                  if (!e.target.value) return
                                  updatePlayerRow(collector.slug, origIdx, 'canonical_name', e.target.value)
                                  mergeByName(collector.slug, origIdx)
                                }}>
                                <option value="">{cx.nameSuggest}</option>
                                {sugg.map(n => <option key={n} value={n}>{n}</option>)}
                              </select>
                            )
                          })()}
                        </div>
                      </td>
                      <td>
                        <select
                          className="input-dark"
                          value={row.rank || ''}
                          onChange={e => updatePlayerRow(collector.slug, origIdx, 'rank', e.target.value)}
                        >
                          {RANKS.map(r => <option key={r} value={r}>{r || '—'}</option>)}
                        </select>
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 3, alignItems: 'center', flexWrap: 'nowrap' }}>
                          <select className="input-dark troop-sel" value={row.troop_g || ''} style={{ width: 44 }}
                            onChange={e => updatePlayerRow(collector.slug, origIdx, 'troop_g', e.target.value)}>
                            <option value="">G</option>
                            {TIERS.map(v => <option key={v} value={v}>{v}</option>)}
                          </select>
                          <select className="input-dark troop-sel" value={row.troop_s || ''} style={{ width: 44 }}
                            onChange={e => updatePlayerRow(collector.slug, origIdx, 'troop_s', e.target.value)}>
                            <option value="">S</option>
                            {TIERS.map(v => <option key={v} value={v}>{v}</option>)}
                          </select>
                          <select className="input-dark troop-sel" value={row.troop_m || ''} style={{ width: 44 }}
                            onChange={e => updatePlayerRow(collector.slug, origIdx, 'troop_m', e.target.value)}>
                            <option value="">M</option>
                            {TIERS.map(v => <option key={v} value={v}>{v}</option>)}
                          </select>
                          {row.troop_g && row.troop_s && row.troop_m
                            ? <span style={{ fontSize: 13, fontWeight: 700, color: '#f9a825', marginLeft: 6, whiteSpace: 'nowrap' }}>
                                G{row.troop_g} S{row.troop_s} M{row.troop_m}
                              </span>
                            : <span style={{ fontSize: 12, color: '#6c7086', marginLeft: 6 }}>—</span>
                          }
                        </div>
                      </td>
                      <td>
                        <input className="input-dark" type="number" min={1} max={999}
                          placeholder="—" style={{ width: 70 }}
                          aria-label={cx.heroPlaceholder}
                          value={row.hero_level ?? ''}
                          onChange={e => updatePlayerRow(collector.slug, origIdx, 'hero_level',
                            e.target.value.replace(/\D/g, '').slice(0, 3))} />
                      </td>
                      <td style={{ textAlign: 'center' }}>
                        <button type="button" className="pult-step pult-step--del" title={cx.hidePlayer}
                          aria-label={`${cx.hidePlayer}: ${row.canonical_name || row.raw_name}`}
                          onClick={() => hidePlayer(collector.slug, row.canonical_name || row.raw_name)}>×</button>
                      </td>
                    </tr>
                    {leaderByCollector[collector.slug] === (row.canonical_name || row.raw_name) && (
                      <tr key={`leader-excl-${origIdx}`}>
                        <td colSpan={7} style={{ paddingLeft: 24, paddingBottom: 10, background: '#1e1e2e' }}>
                          <div style={{ fontSize: 13, color: '#a6adc8', marginBottom: 6 }}>
                            Не считать в статистику:
                          </div>
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
                            {(rowsByCollector[collector.slug] || [])
                              .filter(r => r.is_in_pattern)
                              .map(r => {
                                const label = r.custom_name || r.catalog_id
                                const isExcluded = (leaderExcludedByCollector[collector.slug] || [])
                                  .includes(r.catalog_id)
                                return (
                                  <label key={r.catalog_id}
                                    style={{ display: 'flex', alignItems: 'center', gap: 5,
                                             cursor: 'pointer', fontSize: 13, color: '#cdd6f4' }}>
                                    <input
                                      type="checkbox"
                                      checked={isExcluded}
                                      onChange={e => {
                                        setLeaderExcludedByCollector(prev => {
                                          const current = prev[collector.slug] || []
                                          const next = e.target.checked
                                            ? [...current, r.catalog_id]
                                            : current.filter(id => id !== r.catalog_id)
                                          return { ...prev, [collector.slug]: next }
                                        })
                                      }}
                                    />
                                    {label}
                                  </label>
                                )
                              })}
                          </div>
                        </td>
                      </tr>
                    )}
                    </Fragment>
                  ))}
                </tbody>
              </table>

              {(collector.hidden_players || []).length > 0 && (
                <div style={{ marginTop: 16, padding: '10px 12px', border: '1px dashed #45475a', borderRadius: 8 }}>
                  <div style={{ fontSize: 14, fontWeight: 600, color: '#a6adc8', marginBottom: 8 }}>{cx.hiddenPlayersTitle}</div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                    {collector.hidden_players.map(name => (
                      <span key={name} style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 15, color: '#cdd6f4',
                                                background: '#1e1e2e', border: '1px solid #45475a', borderRadius: 8, padding: '4px 10px' }}>
                        {name}
                        <button type="button" className="pult-link-btn" onClick={() => restorePlayer(collector.slug, name)}>{cx.restorePlayer}</button>
                      </span>
                    ))}
                  </div>
                </div>
              )}

              <button className="chest-pill-btn" onClick={() => addPlayerRow(collector.slug)} style={{ marginTop: 12 }}>
                {cx.addPlayerRow}
              </button>
              <button className="chest-pill-btn chest-pill-btn--primary" disabled={!!savingNames[collector.slug]} onClick={() => savePlayerAliases(collector.slug)} style={{ marginTop: 12, marginLeft: 8 }}>
                {cx.savePlayerAliases}
              </button>
            </div>
            )
          })()}

          {activeTab(collector.slug) === 'mixer' && (
            <div className="norm-panel norm-panel--personal">
            <div className="norm-panel-head"><b>{cx.modePersonalTitle}</b><span>{cx.modePersonalInfo}</span></div>
            <MixerTab lang={lang}
              personal={seasonByCollector[collector.slug]?.personal || DEFAULT_PERSONAL}
              onPersonal={p => updateSeasonField(collector.slug, 'personal', p)}
              quotas={seasonByCollector[collector.slug]?.quotas || DEFAULT_QUOTAS}
              onQuotas={q => updateSeasonField(collector.slug, 'quotas', q)}
              types={mixerTypes(rowsByCollector[collector.slug] || [], collector.catalog_options)}
              allChestTypes={allChestTypes(rowsByCollector[collector.slug] || [], collector.catalog_options)}
              clanPresets={presets}
              dirty={mixerSig(seasonByCollector[collector.slug]) !== savedSigByCollector[collector.slug] || !!pultRowsDirty[collector.slug]}
              onAddChest={(tab, id, points) => addChestFromPult(collector.slug, tab, id, points)}
              quotaEditor={(
                <QuotaEditor inMixer
                  quotas={seasonByCollector[collector.slug]?.quotas || DEFAULT_QUOTAS}
                  personal={seasonByCollector[collector.slug]?.personal || DEFAULT_PERSONAL}
                  cx={cx}
                  onChange={q => updateSeasonField(collector.slug, 'quotas', q)}
                  onPersonal={p => updateSeasonField(collector.slug, 'personal', p)}
                />
              )}
              onSave={p => savePult(collector.slug, p)} />
            </div>
          )}

          {activeTab(collector.slug) === 'history' && (
            <div>
              {!historyByCollector[collector.slug] && (
                <button className="chest-pill-btn" onClick={() => loadHistory(collector.slug)}>
                  {cx.loadHistoryBtn}
                </button>
              )}
              {/* Статистика для подбора формулы квоты EM (спека 02): сезоны × игроки × Герой × квоты */}
              <button className="chest-pill-btn" style={{ marginLeft: 8 }} onClick={async () => {
                try {
                  const blob = await api.dashboardChestsStatsCsv(collector.slug)
                  const a = document.createElement('a')
                  a.href = URL.createObjectURL(blob)
                  a.download = `chests-stats-${collector.kingdom}-${collector.clan}.csv`
                  a.click()
                  URL.revokeObjectURL(a.href)
                } catch (e) { setMsg(e.message) }
              }}>{cx.statsBtn}</button>
              {historyByCollector[collector.slug]?.length === 0 && (
                <div className="text-muted">{cx.historyEmpty}</div>
              )}
              {historyByCollector[collector.slug]?.map(s => (
                <button
                  key={s.id}
                  className="chest-pill-btn"
                  style={{ display: 'block', marginBottom: 8 }}
                  onClick={() => loadSeasonDetail(collector.slug, s.id)}
                >
                  {formatPeriodPoint(s.period_start)} – {formatPeriodPoint(s.period_end)} · {s.total_points} очков
                </button>
              ))}
              {seasonDetailByCollector[collector.slug] && (
                <ChestSummaryTable
                  chestTypes={seasonDetailByCollector[collector.slug].data.chest_types}
                  players={seasonDetailByCollector[collector.slug].data.players}
                  targets={seasonDetailByCollector[collector.slug].data.targets || { points: null, chests: null }}
                  lang={lang}
                />
              )}
            </div>
          )}

          {/* Удалить коллектор — намеренно отдельно внизу карточки, подальше от ссылок
              наверху (владелец 2026-09-25: рядом с публичной ссылкой легко нажать случайно).
              Только хозяину ростера. */}
          {collector.role !== 'manager' && <div style={{ marginTop: 20, paddingTop: 12, borderTop: '1px solid var(--outline)',
                       display: 'flex', justifyContent: 'flex-end', gap: 8, alignItems: 'center' }}>
            {confirmDeleteByCollector[collector.slug] ? (
              <>
                <span style={{ fontSize: 12, color: '#F87171' }}>{cx.deleteCollectorConfirm}</span>
                <button
                  className="chest-pill-btn chest-pill-btn--sm chest-pill-btn--solid-danger"
                  onClick={async () => {
                    try {
                      await api.dashboardChestsDelete(collector.slug)
                      setConfirmDeleteByCollector(prev => ({ ...prev, [collector.slug]: false }))
                      await refresh()
                    } catch (e) {
                      setMsg(e.message || cx.deleteCollectorBtn)
                    }
                  }}
                >{cx.deleteCollectorYes}</button>
                <button
                  className="chest-pill-btn chest-pill-btn--sm"
                  onClick={() => setConfirmDeleteByCollector(prev => ({ ...prev, [collector.slug]: false }))}
                >{cx.closeSeasonNo}</button>
              </>
            ) : (
              <button
                className="chest-pill-btn chest-pill-btn--sm chest-pill-btn--danger"
                onClick={() => setConfirmDeleteByCollector(prev => ({ ...prev, [collector.slug]: true }))}
              >{cx.deleteCollectorBtn}</button>
            )}
          </div>}
        </div>
      ))}

      <ChestsViewer cx={cx} lang={lang} noOwn={collectors.length === 0} />

      {msg && <div className="text-muted" style={{ marginTop: 12 }}>{msg}</div>}
    </div>
  )
}
