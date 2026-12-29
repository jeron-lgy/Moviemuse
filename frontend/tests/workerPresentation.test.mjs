import { test } from 'node:test'
import assert from 'node:assert/strict'
import { activity, elapsed, environment, guidance, overviewState } from '../worker/src/presentation.mjs'

test('the portable Worker explains where to install FFmpeg', () => {
  assert.match(guidance({ action: 'ffmpeg' }), /ffprobe.*PATH/)
})

const ready = {
  compute_enabled: true, controller_synced_at: 100, pairing: { paired: true },
  readiness: { status: 'ready', checks: [{ id: 'compute', status: 'pass' }, { id: 'gpu', status: 'pass' }] }
}
const rows = (...states) => states.map(status => activity({ status, progress: 66, started_at: 10 }))

test('local completion, unconfirmed output and cancellations have distinct meanings', () => {
  const [done, check, cancelled, failed] = rows('worker_done', 'unconfirmed', 'cancelled', 'failed')
  assert.equal(done.group, 'completed')
  assert.equal(done.label, '本机转码完成')
  assert.equal(check.progressText, null)
  assert.equal(check.group, 'unconfirmed')
  const [archived] = rows('archived')
  assert.equal(archived.group, 'archived')
  assert.equal(archived.progressText, null)
  assert.equal(archived.label, '核对已归档')
  assert.equal(cancelled.group, 'cancelled')
  assert.equal(failed.group, 'failed')
  assert.equal(activity({ status: 'failed', status_label: '识别完成 · 翻译失败' }).label, '识别完成 · 翻译失败')
})

test('waiting entries do not crowd running jobs out of the overview', () => {
  const jobs = rows('queued', 'translation_queued', 'waiting', 'running', 'translating', 'cancelling', 'completed')
  const view = overviewState(ready, jobs, environment(ready))
  assert.equal(view.waiting.length, 3)
  assert.equal(view.running.length, 3)
  assert.equal(view.waiting[1].progressText, null)
  assert.equal(view.running[2].label, '正在取消')
  assert.equal(elapsed(view.waiting[0], 70), '—')
  assert.equal(elapsed(view.running[0], 71), '1 分 1 秒')
})

test('pausing admission preserves running jobs and overrides stale readiness', () => {
  const paused = { ...ready, compute_enabled: false }
  const state = environment(paused)
  const view = overviewState(paused, rows('running', 'queued'), state)
  assert.equal(view.title, '已暂停接单')
  assert.equal(view.running.length, 1)
  assert.equal(view.waiting.length, 1)
  assert.equal(state.checks[0].status, 'warning')
  assert.ok(state.healthy)
  assert.equal(ready.readiness.checks[0].status, 'pass')
  const resumed = { ...ready, readiness: { status: 'needs_attention', checks: state.checks } }
  assert.equal(environment(resumed).checks[0].status, 'pass')
})

test('pairing and readiness are different from admitting work', () => {
  const initial = { ...ready, pairing: { paired: false }, controller_synced_at: 0 }
  assert.equal(overviewState(initial, [], environment(initial)).title, '等待控制端配对')
  const problems = [{ id: 'gpu', status: 'fail' }, { id: 'media_write', status: 'fail', label: '输出权限', summary: '不可写' }]
  const fault = { ...ready, readiness: { checks: problems, next_action: { check_id: 'media_write' } } }
  const state = environment(fault)
  assert.equal(state.issue.id, 'media_write')
  assert.equal(overviewState(fault, [], state).title, '输出权限需要检查')
  assert.equal(overviewState(fault, rows('running'), state).title, '正在处理 1 个任务')
  assert.ok(!environment({}, true).healthy)
  assert.ok(!environment({}).healthy)
})
