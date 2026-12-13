// Звания клана в порядке старшинства (владелец 2026-12-13): сортировка столбца «Звание» и мягкая подсветка ячейки.
// В базе звание хранится русским словом — так его пишут все формы сайта.
const RANKS = [
  ['Глава', 'leader'],
  ['Старший', 'senior'],
  ['Офицер', 'officer'],
  ['Ветеран', 'veteran'],
  ['Рядовой', 'private'],
]

// Больше — старше; 0 — звание не указано (при сортировке «по убыванию» такие игроки внизу).
export function rankValue(rank) {
  const i = RANKS.findIndex(([r]) => r === rank)
  return i < 0 ? 0 : RANKS.length - i
}

export function rankClass(rank) {
  const hit = RANKS.find(([r]) => r === rank)
  return hit ? `public-rank--${hit[1]}` : null
}
