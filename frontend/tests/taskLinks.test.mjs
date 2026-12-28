import test from 'node:test'
import assert from 'node:assert/strict'
import { taskLink, subtitleLink, focusLabel, resumeUrl } from '../src/lib/taskLinks.mjs'

test('task links bind to an ID or show all related tasks when no receipt is available', () => {
  assert.equal(taskLink({ id: 'AA-123', standard_task_id: 'job1' }).query.focus, 'postprocess:job1')
  assert.equal(taskLink({ id: 'AA-123' }).query.focus, 'av:AA-123')
  assert.match(focusLabel('av:AA-123'), /AA-123/)
  assert.equal(resumeUrl('AA-123', 'a/b'), '/api/subscriptions/av/AA-123/standard-resume?task_id=a%2Fb')
})

test('subtitle links use explicit job IDs first and file keys for pending remote receipts', () => {
  const files = [{ key: 'a' }, { key: 'b' }]
  assert.equal(subtitleLink({ submitted: 2, job_ids: ['one', 'two'] }, files).query.focus, 'subtitle:one,two')
  assert.equal(subtitleLink({ submitted: 2, background: true }, files).query.focus, 'files:a,b')
  assert.equal(subtitleLink({ submitted: 0 }, files), null)
  assert.equal(subtitleLink({ submitted: 1 }, [{ key: 'a'.repeat(5000) }]).query.origin, 'subtitle')
})
