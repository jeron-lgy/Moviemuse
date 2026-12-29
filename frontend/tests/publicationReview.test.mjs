import test from 'node:test'
import assert from 'node:assert/strict'
import { reviewDecision, reviewScope } from '../src/lib/publicationReview.mjs'

const ready = {
  av_id: 'AAA-001', job_id: 'job-1', task_id: 'task-1',
  eligible: true, archivable: true, result: 'ready', size: 1024 ** 3
}
const independent = { ...ready, av_id: 'BBB-002', job_id: 'job-2', link: 'independent', size: 1024 ** 2 }
const missing = { job_id: 'job-3', result: 'missing', archivable: true, active_missing: true }
const offline = { job_id: 'job-4', result: 'offline', archivable: false }
const archived = { job_id: 'job-5', result: 'archived', archived: true, archive_reason: 'manual' }
const preview = {
  state: 'preview', extended: true, token: 'scope', approval: 'approval', paused: true,
  rows: [ready, independent, missing, offline, archived]
}
function decision(action, selected = [], filter = '', query = '', plan = preview) {
  return reviewDecision(plan, action, reviewScope(plan, filter, query, selected))
}

test('paused review explicitly authorizes only visible ready receipts, never admission or cleanup', () => {
  const all = decision('start')
  assert.deepEqual(all.body, {
    action: 'start', token: 'scope', approval: 'approval', confirmed: true,
    allow_paused: true, ids: ['job-1', 'job-2']
  })
  assert.match(all.message, /保持暂停/)
  assert.match(all.message, /不接单/)
  assert.deepEqual(decision('start', ['job-2']).body.ids, ['job-2'])
  assert.deepEqual(decision('start', [], '', '  bbb-002  ').body.ids, ['job-2'])
  assert.match(decision('start', ['job-1', 'job-3']).message, /1 条选中记录无法核对/)
  assert.equal(decision('start', ['job-3']), null)
  assert.equal(decision('start', [], 'missing'), null)
  assert.equal(decision('start', [], 'archived'), null)
  assert.equal(decision('start', [], '', '', { ...preview, paused: false }).body.allow_paused, undefined)
})

test('archiving requires explicit visible IDs and warns about missing active versions', () => {
  const action = decision('archive', ['job-1', 'job-3'])
  assert.deepEqual(action.body, {
    action: 'archive', confirmed: true, token: 'scope', approval: 'approval', ids: ['job-1', 'job-3']
  })
  assert.match(action.message, /1 条成品缺失/)
  assert.match(action.message, /不会修复缺失/)
  assert.equal(decision('archive'), null)
  assert.equal(decision('archive', ['job-1', 'job-4']), null)
  assert.equal(decision('archive', ['job-1', 'job-2'], 'ready', 'AAA'), null)
  assert.equal(decision('archive', ['job-3', 'job-3'], 'missing'), null)
  assert.equal(decision('start', ['job-2'], 'ready', 'AAA'), null)
  assert.equal(decision('archive', ['job-5'], 'archived'), null)
  assert.equal(decision('archive', ['job-2'], '', '', { ...preview, approval: '' }), null)
})

test('archives remain accessible without contributing to outstanding count or implicit selection', () => {
  const view = reviewScope(preview, '', '', [])
  assert.deepEqual(view.counts, { ready: 2, missing: 1, pending: 1, verified: 0, archived: 1 })
  assert.equal(view.outstanding, 4)
  assert.deepEqual(view.selectable, [ready, independent, missing])
  assert.deepEqual(reviewScope(preview, 'archived', '', []).visible, [archived])
  assert.equal(decision('restore', ['job-5']), null)
  assert.equal(decision('restore', ['job-1']), null)
  assert.equal(decision('restore', [], 'archived'), null)
  assert.deepEqual(decision('restore', ['job-5'], 'archived').body, {
    action: 'restore', confirmed: true, token: 'scope', approval: 'approval', ids: ['job-5']
  })
})

test('archivable filter excludes protected rows while manual review of a prior mismatch stays available', () => {
  const prior = { ...ready, previous_mismatch: true, archivable: false }
  const plan = { ...preview, rows: [prior, independent, missing, offline, archived] }
  const scope = reviewScope(plan, 'archivable', '', [])
  assert.deepEqual(scope.selectable, [independent, missing])
  assert.equal(scope.archivable, 2)
  assert.equal(decision('archive', ['job-1', 'job-3'], '', '', plan), null)
  assert.deepEqual(decision('start', ['job-1'], '', '', plan).body.ids, ['job-1'])
  assert.equal(decision('start', [], '', '', { ...plan, automatic: true }), null)
})

test('running, stopped and completed previews never authorize edits or double-count archived rows', () => {
  const rows = [ready, { ...independent, result: 'verified' }, missing, archived]
  for (const state of ['running', 'stopped', 'done']) {
    const plan = { ...preview, rows, state }
    const view = reviewScope(plan, '', '', [])
    assert.equal(view.outstanding, 2)
    assert.equal(view.counts.verified, 1)
    assert.equal(view.counts.archived, 1)
    if (state === 'stopped') assert.equal(view.counts.pending, 1)
    assert.deepEqual(view.selectable, [])
    assert.equal(decision('start', [], '', '', plan), null)
    assert.equal(decision('archive', ['job-3'], '', '', plan), null)
  }
})

test('older controller uses all eligible rows, without paused override, selective review or archive', () => {
  const old = { ...preview, extended: undefined }
  assert.equal(decision('start', [], '', '', old), null)
  assert.equal(decision('archive', ['job-1'], '', '', old), null)
  const start = decision('start', [], 'missing', '', { ...old, paused: false })
  assert.match(start.message, /2 份成品/)
  assert.deepEqual(start.body, { action: 'start', token: 'scope', approval: 'approval', confirmed: true })
})
