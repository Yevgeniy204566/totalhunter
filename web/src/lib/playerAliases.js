// Строка игрока в кабинете показывает одно (последнее) написание, а в raw_names несёт все.
// «Сохранить» на сервере заменяет словарь имён целиком: написание, которое сайт не отправил,
// стёрлось бы из базы, и старые сундуки перестали бы засчитываться игроку (владелец 2026-12-05).
export function expandAliasRows(rows) {
  const out = []
  for (const row of rows || []) {
    const raws = row.raw_names && row.raw_names.length ? row.raw_names : [row.raw_name]
    for (const raw of raws) out.push({ raw_name: raw, canonical_name: row.canonical_name })
  }
  return out
}
