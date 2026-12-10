// Итог над публичной таблицей (владелец 2026-12-10): столбцы таблицы — ровно те сундуки, что клан
// считает («в учёте», квоты, EMC), поэтому суммируем только их, а не все сундуки игрока.
export function countedChestsTotal(players, chestTypes) {
  let total = 0
  for (const p of players || []) {
    for (const t of chestTypes || []) total += Number(p.counts?.[t]) || 0
  }
  return total
}
