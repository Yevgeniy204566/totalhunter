// Строка сундука в «Учёте» показывает одно (последнее) написание, а в raw_types несёт все.
// «Сохранить» на сервере заменяет словарь сундуков целиком: написание, которое сайт не отправил,
// стёрлось бы из базы, и такие сундуки перестали бы засчитываться (владелец 2026-12-10).
export function expandChestRows(rows) {
  const out = []
  for (const row of rows || []) {
    const { raw_types, ...rest } = row
    const raws = raw_types && raw_types.length ? raw_types : [row.raw_type]
    for (const raw of raws) out.push({ ...rest, raw_type: raw })
  }
  return out
}
