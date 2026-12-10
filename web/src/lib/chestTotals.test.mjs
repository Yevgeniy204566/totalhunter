import test from 'node:test'
import assert from 'node:assert/strict'
import { countedChestsTotal } from './chestTotals.js'

test('итог — все сундуки игроков по столбцам таблицы (то, что клан считает)', () => {
  const players = [
    { name: 'A', counts: { 'Epic Crypt 30': 3, Pumpkin: 2 } },
    { name: 'B', counts: { 'Epic Crypt 30': 1, 'Не в учёте': 50 } },
    { name: 'C', counts: {} },
  ]
  assert.equal(countedChestsTotal(players, ['Epic Crypt 30', 'Pumpkin']), 6)
})

test('пустая таблица — ноль', () => {
  assert.equal(countedChestsTotal([], ['X']), 0)
  assert.equal(countedChestsTotal(undefined, undefined), 0)
})
