import test from 'node:test'
import assert from 'node:assert/strict'
import { candidateFor, defaultTier, historyDecision, manualDecision, visibleHistory } from '../src/lib/historyReview.mjs'

function row(tier, action, id = tier + '-001') {
  const target = 'candidate-' + id
  return { id, tier, action, original_ref: 'old', target, options: [
    { key: target, ref: 'new', path: '/media/demo/new.mp4' },
    { key: 'locked-' + id, blocked: 'reserved' }
  ] }
}
const a = row('A', 'align'), b = row('B', 'rebind'), b2 = row('B', 'rebind', 'B-002')
const c = row('C', 'relocate'), d = row('D', 'keep'), e = row('E', 'choose'), e2 = row('E', 'review', 'E-002')
const plan = { token: 'preview', subscriptions: [a, b, b2, c, d, e, e2] }
const visible = (tier, query = '') => visibleHistory(plan.subscriptions, tier, query)

test('manual tier opens ahead of display-only records and separates unavailable sources', () => {
  const rows = [row('A', 'keep'), d, e, e2]
  assert.equal(defaultTier(rows, '', ''), 'E')
  assert.equal(defaultTier(rows, 'D', ''), 'D')
  assert.equal(defaultTier(rows, '', d.id), 'D')
  assert.deepEqual(visibleHistory(rows, 'E', 'Ｅ００１', 'choose'), [e])
  assert.deepEqual(visibleHistory(rows, 'E', '', 'review'), [e2])
  assert.deepEqual(visibleHistory(rows, 'E', 'e-002', 'choose'), [])
  assert.equal(historyDecision(plan, 'E', [e], [e.id]), null)
})

test('history selection is limited to the visible tier and filter', () => {
  const filtered = visible('B', ' b-002 ')
  assert.deepEqual(filtered, [b2])
  assert.equal(historyDecision(plan, 'B', filtered, [b.id, b2.id]), null)
  assert.equal(historyDecision(plan, 'B', plan.subscriptions, [c.id]), null)
  assert.equal(historyDecision(plan, 'B', visible('B'), [b.id, b.id]), null)
  assert.equal(historyDecision(plan, 'B', visible('B'), []), null)
  assert.equal(historyDecision({ ...plan, token: '' }, 'B', visible('B'), [b.id]), null)
})

test('A submits only status alignment, D never submits, completed A is read only', () => {
  assert.deepEqual(historyDecision(plan, 'A', visible('A'), [a.id]).body,
    { action: 'align', ids: [a.id], token: plan.token, confirmed: true })
  assert.equal(historyDecision(plan, 'D', visible('D'), [d.id]), null)
  const done = row('A', 'keep')
  assert.equal(historyDecision({ ...plan, subscriptions: [done] }, 'A', [done], [done.id]), null)
})

test('B and C include only server candidate keys and disclose old and new references', () => {
  for (const tier of ['B', 'C']) {
    const rows = visible(tier)
    const ids = rows.map(r => r.id)
    const { body, message } = historyDecision(plan, tier, rows, ids)
    assert.deepEqual(body, { action: rows[0].action, ids, token: plan.token, confirmed: true,
      targets: Object.fromEntries(rows.map(r => [r.id, r.target])) })
    assert.match(message, /old → new/)
    assert.doesNotMatch(JSON.stringify(body), /media/)
    assert.equal(candidateFor(rows[0], 'locked-' + rows[0].id), undefined)
  }
})

test('E rejects incomplete drafts, unavailable versions and mismatched candidates', () => {
  assert.equal(manualDecision(plan, new Map()), null)
  const draft = new Map([[e.id, e.target]])
  assert.equal(manualDecision({ ...plan, token: '' }, draft), null)
  for (const other of [e2, a, d, row('E', 'choose', 'X')]) {
    assert.equal(manualDecision(plan, new Map([...draft, [other.id, other.target]])), null)
  }
  for (const key of ['', null, undefined, 'forged', 'locked-' + e.id, b.target]) {
    assert.equal(manualDecision(plan, new Map([[e.id, key]])), null)
  }
})

test('E reviews the entire draft with exactly one explicit choice per film across filters', () => {
  const third = row('E', 'choose', 'E-003')
  third.options.push({ key: 'revised', ref: 'another' })
  const batch = { ...plan, subscriptions: [...plan.subscriptions, third] }
  const draft = new Map([[third.id, third.target], [e.id, null]])
  assert.equal(manualDecision(batch, draft), null)
  draft.set(e.id, e.target)
  draft.set(third.id, 'revised')
  assert.deepEqual(visibleHistory(batch.subscriptions, 'E', e.id), [e])
  const { body, entries } = manualDecision(batch, draft)
  assert.deepEqual(entries, [{ row: third, option: third.options[2] }, { row: e, option: e.options[0] }])
  assert.deepEqual(body, { action: 'choose', token: plan.token, confirmed: true, ids: [third.id, e.id],
    targets: { [third.id]: 'revised', [e.id]: e.target } })
  draft.delete(third.id)
  assert.deepEqual(manualDecision(batch, draft).body.ids, [e.id])
})
