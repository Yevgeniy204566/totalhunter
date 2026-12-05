import test from 'node:test'
import assert from 'node:assert/strict'
import { expandAliasRows } from './playerAliases.js'

test('все скрытые написания уходят с правильным именем строки', () => {
  const rows = [{ raw_name: 'Дерэл b', raw_names: ['Дерэл b', 'Дерэль_', 'Дерэль'], canonical_name: 'Дерель', rank: 'R1' }]
  assert.deepEqual(expandAliasRows(rows), [
    { raw_name: 'Дерэл b', canonical_name: 'Дерель' },
    { raw_name: 'Дерэль_', canonical_name: 'Дерель' },
    { raw_name: 'Дерэль', canonical_name: 'Дерель' },
  ])
})

test('строка без raw_names (добавлена вручную) отправляется как есть', () => {
  assert.deepEqual(expandAliasRows([{ raw_name: '', canonical_name: 'Новичок' }]),
    [{ raw_name: '', canonical_name: 'Новичок' }])
})
