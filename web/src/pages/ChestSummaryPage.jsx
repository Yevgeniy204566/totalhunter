import { Fragment, useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { fetchChestSummary, fetchChestByKingdomSlug, fetchChestHistory, fetchChestHistorySeason } from '../api.js'
import ChestSummaryTable from '../components/ChestSummaryTable.jsx'
import EmcQuotaPublic from '../components/EmcQuotaPublic.jsx'
import HeroPointsPublic from '../components/HeroPointsPublic.jsx'
import { useQuotaLabel } from '../lib/quotaLabel.js'
import { chooseLabelLang } from '../i18n/labelStore.js'

// Публичная таблица: RU/EN со своим переключателем (владелец 2026-09-26). Адрес /c/... не
// несёт язык, поэтому общий useLang тут всегда дал бы 'en'. Остальные языки — переводчик
// браузера; ники/клан/названия сундуков помечены translate="no", чтобы он их не портил.
const TXT = {
  ru: {
    ended: 'Сбор завершён',
    left: (d, h, m) => `Осталось: ${d} дн. ${h} ч. ${m} мин.`,
    stoppedTitle: '⏸ Учёт сундуков остановлен.',
    stoppedText: 'Лидер клана завершил сезон досрочно. Новый сезон пока не начат — данные не обновляются. Предыдущие сезоны доступны во вкладке «История».',
    targetTitle: 'Цели сезона',
    pointsWord: 'очков',
    tz: 'Часовой пояс',
    editOpen: '✏️ Войска', editClose: '✕ Закрыть',
    updated: 'Последнее обновление',
    tabCurrent: 'Текущий сезон', tabHistory: 'История', tabEmc: 'Квота EMC', tabHero: 'Нормы по Герою',
    historyEmpty: 'Архив пока пуст — сезоны появятся здесь после первого автозакрытия.',
    points: 'очков', back: '← Назад к списку сезонов',
  },
  en: {
    ended: 'Collection finished',
    left: (d, h, m) => `Time left: ${d}d ${h}h ${m}m`,
    stoppedTitle: '⏸ Chest tracking is stopped.',
    stoppedText: 'The clan leader ended the season early. A new season has not started yet — data is not updated. Previous seasons are in the "History" tab.',
    targetTitle: 'Season targets',
    pointsWord: 'points',
    tz: 'Time zone',
    editOpen: '✏️ Troops', editClose: '✕ Close',
    updated: 'Last update',
    tabCurrent: 'Current season', tabHistory: 'History', tabEmc: 'EMC quota', tabHero: 'Hero norms',
    historyEmpty: 'The archive is empty — seasons will appear here after the first auto-close.',
    points: 'points', back: '← Back to seasons',
  },
}

function initialLang() {
  try {
    const saved = localStorage.getItem('th_lang')
    if (saved === 'ru' || saved === 'en') return saved
  } catch { /* приватный режим */ }
  return (navigator.language || '').toLowerCase().startsWith('ru') ? 'ru' : 'en'
}

function remainingMillis(periodEndIso, offsetMinutes) {
  const [datePart, timePart] = periodEndIso.split('T')
  const [y, mo, d] = datePart.split('-').map(Number)
  const [h, mi, s] = (timePart || '00:00:00').split(':').map(Number)
  const periodEndMillis = Date.UTC(y, mo - 1, d, h, mi, s || 0)
  const clanNowMillis = Date.now() + offsetMinutes * 60000
  return periodEndMillis - clanNowMillis
}

// Цвет таймера: пока до конца сезона больше 3 дней — обычный синий (цвет плашки). За 3 дня сразу розовый и дальше
// всё краснее, к концу сезона — красный (владелец 2026-12-13: раньше переход шёл от синего, и красным таймер был
// лишь последние часы — игроки не успевали заметить, что пора добирать норму).
const WARN_MS = 3 * 24 * 3600 * 1000
const TIMER_PINK = [249, 168, 212]
const TIMER_RED = [239, 68, 68]
function timerColor(remaining) {
  if (remaining >= WARN_MS) return null
  const k = Math.min(1, Math.max(0, 1 - remaining / WARN_MS)) // 0 — осталось 3 дня, 1 — время вышло
  const c = TIMER_PINK.map((v, i) => Math.round(v + (TIMER_RED[i] - v) * k))
  return `rgb(${c[0]}, ${c[1]}, ${c[2]})`
}

function formatRemaining(periodEndIso, offsetMinutes, t) {
  const remaining = remainingMillis(periodEndIso, offsetMinutes)
  if (remaining <= 0) return t.ended
  const totalMinutes = Math.floor(remaining / 60000)
  const days = Math.floor(totalMinutes / (24 * 60))
  const hours = Math.floor((totalMinutes % (24 * 60)) / 60)
  const minutes = totalMinutes % 60
  return t.left(days, hours, minutes)
}

function CountdownTimer({ periodEnd, offsetMinutes, t }) {
  const [label, setLabel] = useState(() => formatRemaining(periodEnd, offsetMinutes, t))
  const [color, setColor] = useState(() => timerColor(remainingMillis(periodEnd, offsetMinutes)))

  useEffect(() => {
    const tick = () => {
      setLabel(formatRemaining(periodEnd, offsetMinutes, t))
      setColor(timerColor(remainingMillis(periodEnd, offsetMinutes)))
    }
    tick()
    const id = setInterval(tick, 60000)
    return () => clearInterval(id)
  }, [periodEnd, offsetMinutes, t])

  return <span className="public-season-badge public-season-timer" style={color ? { color, borderColor: color } : undefined}>{label}</span>
}

function formatOffsetLabel(offsetMinutes) {
  const sign = offsetMinutes >= 0 ? '+' : '-'
  const abs = Math.abs(offsetMinutes)
  const h = String(Math.floor(abs / 60)).padStart(2, '0')
  const m = String(abs % 60).padStart(2, '0')
  return `${sign}${h}:${m}`
}

function formatUpdatedAt(isoString) {
  const [datePart, timePart] = isoString.split('T')
  const [y, mo, d] = datePart.split('-').map(Number)
  const [h, mi] = (timePart || '00:00:00').split(':').map(Number)
  return `${String(d).padStart(2, '0')}.${String(mo).padStart(2, '0')}.${y} ${String(h).padStart(2, '0')}:${String(mi).padStart(2, '0')}`
}

function formatPeriodPoint(isoString) {
  const [datePart, timePart] = isoString.split('T')
  const [, mo, d] = datePart.split('-').map(Number)
  const [h, mi] = (timePart || '00:00:00').split(':').map(Number)
  return `${String(d).padStart(2, '0')}.${String(mo).padStart(2, '0')} ${String(h).padStart(2, '0')}:${String(mi).padStart(2, '0')}`
}

// neutral — нейтральный домен: без логотипа и ссылки на лендинг сервиса
export default function ChestSummaryPage({ neutral = false }) {
  const { slug, kingdom, number } = useParams()
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [tab, setTab] = useState('current')
  const [history, setHistory] = useState(null)
  const [historyError, setHistoryError] = useState('')
  const [selectedSeasonId, setSelectedSeasonId] = useState(null)
  const [seasonDetail, setSeasonDetail] = useState(null)
  const [editMode, setEditMode] = useState(false)
  const [lang, setLang] = useState(initialLang)
  const qLabel = useQuotaLabel(lang)
  const navigate = useNavigate()
  // Открыли по «сырому» адресу (/c/229/Феникс → %D0%A4...) или старому /chests/{slug} —
  // показываем в адресной строке читаемую ссылку с сервера (/c/229/feniks).
  useEffect(() => {
    if (!data?.public_url && !data?.public_path) return
    try {
      const path = data.public_path || new URL(data.public_url).pathname
      if (decodeURIComponent(window.location.pathname) !== decodeURIComponent(path)) {
        navigate(path, { replace: true })
      }
    } catch { /* некорректный url — оставляем как есть */ }
  }, [data?.public_url, data?.public_path])  // eslint-disable-line react-hooks/exhaustive-deps
  const t = TXT[lang]
  function toggleLang() {
    const next = lang === 'ru' ? 'en' : 'ru'
    try { localStorage.setItem('th_lang', next) } catch { /* приватный режим */ }
    // Кнопка RU/EN выбирает и язык подписей столбцов: раньше сохранённый выбор подписей («ru») был главнее кнопки,
    // и после нажатия EN названия квот оставались русскими (владелец 2026-11-02)
    chooseLabelLang(next)
    setLang(next)
  }
  // Общий LangProvider ставит <html lang="en"> для любого адреса вне /ru — перебиваем после
  // него (его эффект выполняется позже нашего), чтобы переводчик браузера видел верный язык.
  useEffect(() => {
    const id = setTimeout(() => document.documentElement.setAttribute('lang', lang), 0)
    return () => clearTimeout(id)
  }, [lang])

  useEffect(() => {
    if (neutral && data?.clan) document.title = data.clan
  }, [neutral, data?.clan])

  // kingdom param is present on /c/:kingdom/:slug route, absent on /chests/:slug route
  const internalSlug = data?.collector_slug || (!kingdom ? slug : null)

  const loadData = () => {
    const loader = kingdom
      ? fetchChestByKingdomSlug(kingdom, slug, number)
      : fetchChestSummary(slug)
    loader.then(setData).catch(e => setError(e.message || 'not found'))
  }

  useEffect(() => { loadData() }, [slug, kingdom, number])  // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (tab !== 'history' || history || !internalSlug) return
    fetchChestHistory(internalSlug).then(setHistory).catch(e => setHistoryError(e.message || 'error'))
  }, [tab, internalSlug, history])

  useEffect(() => {
    if (selectedSeasonId == null || !internalSlug) return
    setSeasonDetail(null)
    fetchChestHistorySeason(internalSlug, selectedSeasonId).then(setSeasonDetail)
  }, [selectedSeasonId, internalSlug])

  if (error) return <div className="page-content public-summary-page">{error}</div>
  if (!data) return <div className="page-content public-summary-page text-muted">...</div>

  const updatedLabel = data.updated_at
    ? formatUpdatedAt(data.updated_at)
    : '—'

  const targets = data.targets || { points: null, chests: null }
  // Вкладка с таблицей квоты — только если лидер применил модель EMC к одной из квот
  const emcQuota = (targets.quotas || []).find(q => q.mode === 'emc_table')
  const heroQuota = targets.personal
  // Все цели сезона (владелец 2026-09-26): очки + каждая квота со своей целью; архив до
  // квот — прежняя одна цель по сундукам.
  // Число цели выделено цветом и жирным; на телефоне цели — столбиком (владелец 2026-09-28).
  const targetParts = [
    ...(targets.points != null ? [{ key: 'points', value: targets.points, after: ` ${t.pointsWord}` }] : []),
    ...(Array.isArray(targets.quotas)
      ? targets.quotas.filter(q => q.target != null)
          .map(q => ({ key: `q${q.slot}`, before: `${qLabel(q.name)}: `, value: q.target }))
      : (targets.chests != null ? [{ key: 'legacy', before: 'Epic: ', value: targets.chests }] : [])),
  ]
  const hasSeasonTargets = targetParts.length > 0

  // Вкладки — внизу, под таблицей (владелец 2026-12-10): таблица начинается сразу под шапкой.
  const tabsNode = (
      <div className="chest-tabs chest-tabs--pill">
        <button
          className={`chest-tab chest-tab--pill ${tab === 'current' ? 'chest-tab--active' : ''}`}
          onClick={() => setTab('current')}
        >
          {t.tabCurrent}
        </button>
        <button
          className={`chest-tab chest-tab--pill ${tab === 'history' ? 'chest-tab--active' : ''}`}
          onClick={() => setTab('history')}
        >
          {t.tabHistory}
        </button>
        {emcQuota && (
          <button
            className={`chest-tab chest-tab--pill ${tab === 'emc' ? 'chest-tab--active' : ''}`}
            onClick={() => setTab('emc')}
          >
            {t.tabEmc}
          </button>
        )}
        {heroQuota && (
          <button
            className={`chest-tab chest-tab--pill ${tab === 'hero' ? 'chest-tab--active' : ''}`}
            onClick={() => setTab('hero')}
          >
            {t.tabHero}
          </button>
        )}
      </div>
  )

  return (
    <div className="page-content public-summary-page">
      {/* Переход на лендинг — тот же логотип, что в шапке кабинета (владелец 2026-09-26) */}
      {/* Логотип, название клана и язык — одной строкой (владелец 2026-12-13): отдельная строка под кнопкой языка съедала место */}
      <div className="public-head-line">
        {!neutral && (
        <Link to="/" translate="no" className="notranslate" style={{
          display: 'inline-flex', alignItems: 'center', gap: 10,
          textDecoration: 'none', fontWeight: 700, fontSize: 18, letterSpacing: '0.3px',
        }}>
          <span style={{ fontSize: 20, color: 'var(--accent)' }}>⚔</span>
          <span className="header-logo-text" style={{ color: 'var(--accent)', textShadow: '0 0 14px var(--accent-glow)' }}>Total</span>
          <span className="header-logo-text" style={{ color: 'var(--on-surface)' }}>Hunter</span>
        </Link>
        )}
        <h1 className="public-summary-title notranslate" translate="no">
          {/* «ELDORADO 229» — клан, затем королевство, без «/» (владелец 2026-09-26) */}
          <span className="public-clan-label">{data.clan}</span>
          <span className="public-kingdom-label" style={{ marginLeft: '0.35em' }}>{data.kingdom}</span>
        </h1>
        <button type="button" className="public-lang-toggle notranslate" translate="no" onClick={toggleLang}>
          {lang === 'ru' ? 'EN' : 'RU'}
        </button>
      </div>

      {data.stopped_at && (
        <div style={{
          background: 'rgba(248,113,113,0.1)',
          border: '1px solid rgba(248,113,113,0.35)',
          borderRadius: 10,
          padding: '12px 18px',
          marginBottom: 16,
          color: '#FCA5A5',
          fontSize: 14,
          lineHeight: 1.5,
        }}>
          <strong>{t.stoppedTitle}</strong><br />
          {t.stoppedText}
        </div>
      )}

      <div className="public-season-info">
        {hasSeasonTargets && (
          <>
            {/* ПК: все цели одной плашкой в строку */}
            <span className="public-season-badge public-targets-desktop">
              {t.targetTitle}:{' '}
              <span translate="no" className="notranslate">
                {targetParts.map((part, i) => (
                  <span key={part.key}>
                    {i > 0 && ' · '}
                    {part.before}<b translate="no" className="public-target-num">{Number(part.value).toLocaleString('ru-RU')}</b>{part.after}
                  </span>
                ))}
              </span>
            </span>
            {/* Телефон: 1-я строка — очки, 2-я — все квоты вместе (владелец 2026-09-28) */}
            {[targetParts.filter(p => p.key === 'points'), targetParts.filter(p => p.key !== 'points')]
              .filter(row => row.length > 0)
              .map((row, r) => (
                <Fragment key={r}>
                  <span className="public-season-badge public-targets-mobile">
                    {r === 0 && `${t.targetTitle}: `}
                    <span translate="no" className="notranslate">
                      {row.map((part, i) => (
                        <span key={part.key}>
                          {i > 0 && ' · '}
                          {part.before}<b translate="no" className="public-target-num">{Number(part.value).toLocaleString('ru-RU')}</b>{part.after}
                        </span>
                      ))}
                    </span>
                  </span>
                  {/* перенос строки во flex: плашка по размеру текста, но на своей строке */}
                  <span className="public-targets-break" />
                </Fragment>
              ))}
          </>
        )}
        {hasSeasonTargets && data.timezone_offset_minutes != null && (
          <span className="public-season-badge">
            {t.tz}: UTC{formatOffsetLabel(data.timezone_offset_minutes)}
          </span>
        )}
        {hasSeasonTargets && data.period_start && data.period_end && (
          <span className="public-season-badge">
            {formatPeriodPoint(data.period_start)} – {formatPeriodPoint(data.period_end)}
          </span>
        )}
        {hasSeasonTargets && data.period_end && (
          <CountdownTimer periodEnd={data.period_end} offsetMinutes={data.timezone_offset_minutes ?? 0} t={t} />
        )}
        {/* «Последнее обновление» — такая же плашка, как остальные в этой строке (владелец 2026-11-02) */}
        <span className="public-season-badge">
          {t.updated}: <b translate="no" className="public-target-num notranslate">{updatedLabel}</b>
        </span>
      </div>

      <div className="public-summary-divider" />

      {tab === 'emc' && emcQuota && <EmcQuotaPublic model={emcQuota.emc || {}} lang={lang} />}
      {tab === 'hero' && heroQuota && (
        <HeroPointsPublic model={heroQuota} emcModel={(targets.quotas || []).find(q => q.slot === 2)?.emc} players={data.players}
                          meta={data.chest_type_meta} lang={lang} />
      )}

      {tab === 'current' && (
        <>
          <ChestSummaryTable
            chestTypes={data.chest_types}
            chestTypeMeta={data.chest_type_meta}
            players={data.players}
            targets={targets}
            editMode={editMode}
            collectorSlug={internalSlug}
            lang={lang}
            allowPin={!editMode}
            // «Войска» — рядом с «Герой» над таблицей (владелец 2026-09-28)
            editButton={
              <button
                className="chest-pill-btn chest-pill-btn--sm"
                style={{ marginRight: 8 }}
                onClick={() => {
                  if (editMode) { setEditMode(false); loadData() }
                  else { setEditMode(true) }
                }}
              >
                {editMode ? t.editClose : t.editOpen}
              </button>
            }
          />
        </>
      )}

      {tab === 'history' && !selectedSeasonId && (
        <div className="chest-history-list">
          {historyError && <div className="text-muted">{historyError}</div>}
          {!historyError && !history && <div className="text-muted">...</div>}
          {history && history.seasons.length === 0 && (
            <div className="text-muted">{t.historyEmpty}</div>
          )}
          {history && history.seasons.map(s => (
            <button
              key={s.id}
              className="public-season-badge"
              onClick={() => setSelectedSeasonId(s.id)}
              style={{ display: 'block', marginBottom: 8, cursor: 'pointer' }}
            >
              {formatPeriodPoint(s.period_start)} – {formatPeriodPoint(s.period_end)} · {s.total_points} {t.points}
            </button>
          ))}
        </div>
      )}

      {tab === 'history' && selectedSeasonId && (
        <div>
          <button className="public-season-badge" onClick={() => { setSelectedSeasonId(null); setSeasonDetail(null) }} style={{ marginBottom: 12, cursor: 'pointer' }}>
            {t.back}
          </button>
          {!seasonDetail && <div className="text-muted">...</div>}
          {seasonDetail && (
            <ChestSummaryTable
              chestTypes={seasonDetail.chest_types}
              players={seasonDetail.players}
              targets={seasonDetail.targets || { points: null, chests: null }}
              lang={lang}
            />
          )}
        </div>
      )}

      <div className="public-tabs-bottom">{tabsNode}</div>
    </div>
  )
}
