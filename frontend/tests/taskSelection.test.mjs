import test from 'node:test'
import assert from 'node:assert/strict'
import { checkSelection, eligible } from '../src/lib/taskSelection.mjs'

test('cross-page snapshot excludes stale, unchecked and new records', () => {
  const all = Array.from({ length: 263 }, (_, id) => ({ id, version: 1, status: 'waiting_worker', canRun: true }))
  const chosen = all.slice(0, 262).filter(item => item.id !== 25)
  const fresh = all.map(item => item.id === 35 ? { ...item, version: 2 } : item)
  const { valid, skipped } = checkSelection(chosen, fresh, 'run')
  assert.equal(valid.length, 260)
  assert.equal(skipped.length, 1)
  assert.equal(valid.some(item => [25, 35, 262].includes(item.id)), false)
})

test('batch retry never regenerates successful independent subtitles', () => {
  const job = { sourceType: 'subtitle', status: 'completed', canRetry: true }
  assert.equal(eligible(job, 'retry'), false)
  assert.equal(eligible({ ...job, partial: true }, 'retry'), true)
})
