import test from 'node:test'
import assert from 'node:assert/strict'
import { rankValue, rankClass } from './rankOrder.js'

test('порядок званий: Глава > Старший > Офицер > Ветеран > Рядовой > без звания', () => {
  const order = ['Рядовой', null, 'Глава', 'Ветеран', '', 'Офицер', 'Старший']
    .sort((a, b) => rankValue(b) - rankValue(a))
  assert.deepEqual(order.slice(0, 5), ['Глава', 'Старший', 'Офицер', 'Ветеран', 'Рядовой'])
  assert.equal(rankValue(null), 0)
  assert.equal(rankValue(''), 0)
})

test('неизвестное звание считается «без звания»', () => {
  assert.equal(rankValue('Король'), 0)
  assert.equal(rankClass('Король'), null)
})

test('у каждого звания свой класс подсветки', () => {
  const cls = ['Глава', 'Старший', 'Офицер', 'Ветеран', 'Рядовой'].map(rankClass)
  assert.equal(new Set(cls).size, 5)
  assert.equal(rankClass(null), null)
})
