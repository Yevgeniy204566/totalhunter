import test from 'node:test'
import assert from 'node:assert/strict'
import { expandChestRows } from './chestRows.js'

test('все скрытые написания сундука уходят с настройками строки', () => {
  const rows = [{ raw_type: 'Epic Cryp1', raw_types: ['Epic Cryp1', 'Epic Crypt'], catalog_id: 'Epic Crypt 30',
    custom_name: null, points: 80, is_in_pattern: true, quota_slot: 1, total_ever: 3 }]
  assert.deepEqual(expandChestRows(rows), [
    { raw_type: 'Epic Cryp1', catalog_id: 'Epic Crypt 30', custom_name: null, points: 80, is_in_pattern: true, quota_slot: 1, total_ever: 3 },
    { raw_type: 'Epic Crypt', catalog_id: 'Epic Crypt 30', custom_name: null, points: 80, is_in_pattern: true, quota_slot: 1, total_ever: 3 },
  ])
})

test('строка без написаний (добавлена вручную или из пресета) отправляется как есть', () => {
  const row = { raw_type: null, catalog_id: 'Common Crypt 5', custom_name: null, points: 5, is_in_pattern: true, quota_slot: null }
  assert.deepEqual(expandChestRows([row]), [row])
  assert.deepEqual(expandChestRows([{ ...row, raw_types: [] }]), [row])
})
