import assert from 'node:assert/strict'
import test from 'node:test'
import { submitTasks, taskReport } from '../src/lib/taskActions.mjs'

test('转码取消未确认时不删除，确认以后才能删除', async () => {
  const job = task('worker', { canCancelTranscode: true, cancelBeforeDelete: true })
  const calls = []
  const api = {
    postJson: async () => ({ status: 'cancel_pending', worker_cancel_confirmed: false }),
    deleteJson: async path => { calls.push(path); return { status: 'ok', deleted: job } }
  }
  const [pending] = await submitTasks('delete', [job], api)
  assert.equal(pending.outcome, 'failed')
  assert.match(pending.message, /转码/)
  api.postJson = async () => ({ status: 'ignored' })
  assert.equal((await submitTasks('delete', [job], api))[0].outcome, 'failed')
  assert.deepEqual(calls, [])
  api.postJson = async () => ({ status: 'ignored', worker_cancel_confirmed: true })
  const [confirmed] = await submitTasks('cancel', [job], api)
  assert.equal(confirmed.outcome, 'accepted')
  assert.match(confirmed.message, /已确认转码停止/)
  assert.equal((await submitTasks('delete', [job], api))[0].outcome, 'accepted')
  assert.deepEqual(calls, ['/api/postprocess/tasks/worker'])
})

test('缺少原文时只提交重新识别，保留原翻译重试接口', async () => {
  const paths = []
  const jobs = [task('a', { canRetry: true, retryRecognition: true }), task('b', { canRetry: true })]
  await submitTasks('retry', jobs, {
    postJson: async path => { paths.push(path); return { status: 'subtitle_processing' } }
  })
  assert.deepEqual(paths, ['/api/postprocess/tasks/a/recognize-subtitles', '/api/postprocess/tasks/b/retry'])
})

test('同番号冲突的重试显示核对提示', async () => {
  const [item] = await submitTasks('retry', [task('job', { canRetry: true })], {
    postJson: async () => ({ status: 'skipped', reason: 'same_av_conflict' })
  })
  assert.equal(item.outcome, 'skipped')
  assert.match(item.message, /同番号/)
})

test('派发回执丢失或算力暂停时显示等待原因，不误报成功', async () => {
  const jobs = [task('job', { canRetry: true })]
  for (const [status, reason, expected] of [
    ['sent_to_worker', 'worker_ack_pending', /等待核对/],
    ['waiting_worker', 'worker_paused', /暂停/],
    ['waiting_worker', 'worker_incompatible', /协议或能力不兼容/]
  ]) {
    const results = await submitTasks('retry', jobs, { postJson: async () => ({ dispatch: { status, reason } }) })
    assert.equal(results[0].outcome, 'waiting')
    assert.match(results[0].message, expected)
  }
})

function task(id, props = {}) {
  return { sourceType: 'postprocess', rawId: id, id: `postprocess:${id}`, title: `任务${id}`, ...props }
}

function subtitle(id, props = {}) {
  return { sourceType: 'subtitle', fileId: id, id: `subtitle:${id}`, title: `字幕${id}`, ...props }
}

test('批量运行仅提交一次，按 ID 对应留队、失败和跳过项', async () => {
  const jobs = ['a', 'b', 'c'].map(id => task(id, { canRun: true }))
  jobs.push(subtitle('a'))
  const selected = new Set(jobs.map(job => job.id))
  const calls = []
  const results = await submitTasks('run', jobs, {
    postJson: async (path, body) => {
      calls.push([path, body])
      return { results: [
        { task_id: 'c', outcome: 'waiting', reason: 'concurrency_full', status: 'ready_to_run' },
        { task_id: 'a', outcome: 'accepted', status: 'sent_to_worker' },
        { task_id: 'b', outcome: 'failed', status: 'ready_to_run', error: '路径未授权' }
      ] }
    }
  }, { bulk: true })
  assert.deepEqual(calls, [['/api/postprocess/tasks/run-selected', { task_ids: ['a', 'b', 'c'] }]])
  assert.deepEqual(results.map(item => item.outcome), ['accepted', 'failed', 'waiting', 'skipped'])
  const report = taskReport('run', results, selected)
  assert.match(report.summary, /已受理 1，留队 1，跳过 1，失败 1/)
  assert.match(report.details[0], /任务b.*路径未授权/)
  assert.match(report.details[1], /并发已满/)
  assert.deepEqual([...selected], ['postprocess:b', 'subtitle:a'])
})

test('批量重试识别 HTTP 成功中的派发和下载失败，并继续下一项', async () => {
  const jobs = ['a', 'b', 'c', 'd', 'e'].map(id => task(id, { canRetry: true }))
  jobs.push(subtitle('f', { canRetry: true }), task('disabled'))
  const responses = [
    { dispatch: { status: 'ready_to_run', error: '派发失败' } },
    { download_result: { status: 'not_found', message: '没有资源' } },
    { dispatch: { status: 'skipped', reason: 'status_changed' } },
    { status: 'waiting_worker' },
    new Error('连接失败'),
    { status: 'ok', job: { status: 'queued' } }
  ]
  const calls = []
  const results = await submitTasks('retry', jobs, {
    postJson: async path => {
      calls.push(path)
      const response = responses.shift()
      if (response instanceof Error) throw response
      return response
    }
  }, { bulk: true })
  assert.equal(calls.length, 6)
  assert.equal(calls.at(-1), '/api/subtitle/jobs/f/retry')
  assert.deepEqual(results.map(item => item.outcome), ['failed', 'failed', 'skipped', 'waiting', 'failed', 'accepted', 'skipped'])
  assert.deepEqual(results.slice(0, 3).map(item => item.message), ['派发失败', '没有资源', '任务状态已变化'])
})

test('取消未确认不删除，其他删除失败不打断批次', async () => {
  const calls = []
  const jobs = [
    task('a', { cancelBeforeDelete: true, repairingSubtitle: true }),
    task('b'), subtitle('c', { cancelBeforeDelete: true }), task('d')
  ]
  const results = await submitTasks('delete', jobs, {
    postJson: async path => {
      calls.push(path)
      return path.includes('/a/') ? { status: 'completed', worker_cancel_confirmed: false } : { status: 'cancelled' }
    },
    deleteJson: async path => {
      calls.push(path)
      if (path.endsWith('/b')) throw new Error('拒绝删除')
      return { status: 'ok', deleted: path.endsWith('/d') ? null : { id: 'c' } }
    }
  })
  assert.deepEqual(calls, ['/api/postprocess/tasks/a/cancel', '/api/postprocess/tasks/b',
    '/api/subtitle/jobs/c/cancel', '/api/subtitle/jobs/c', '/api/postprocess/tasks/d'])
  assert.deepEqual(results.map(item => item.outcome), ['failed', 'failed', 'accepted', 'failed'])
  assert.match(results[0].message, /尚未确认/)
})

test('结果缺失和接口异常均保留选择，不重复派发', async () => {
  const jobs = [task('a', { canRun: true })]
  for (const postJson of [async () => ({ results: [] }), async () => { throw new Error('请求超时') }]) {
    const selected = new Set([jobs[0].id])
    const results = await submitTasks('run', jobs, { postJson }, { bulk: true })
    assert.ok(taskReport('run', results, selected).failed)
    assert.equal(selected.size, 1)
  }
})

test('单项重试保留仅翻译提示，运行显示具体校验错误', async () => {
  const jobs = [task('a', { canRetry: true, canRun: true })]
  const retry = await submitTasks('retry', jobs, { postJson: async () => ({ status: 'subtitle_processing', translation_only: true }) })
  assert.match(taskReport('retry', retry, new Set()).summary, /只重新执行翻译/)
  const run = await submitTasks('run', jobs, { postJson: async () => ({ status: 'failed', validation: { reason: '缺少视频流' } }) })
  assert.equal(run[0].message, '缺少视频流')
})

test('核对停止只允许单项确认，回执必须匹配本次执行 ID', async () => {
  const job = task('worker', { canCancelTranscode: true, cancelReviewJobId: 'attempt', cancelBeforeDelete: true })
  const calls = []
  const api = {
    postJson: async (path, body) => {
      calls.push({ path, body })
      return { confirmation: 'manual', job_id: calls.length === 1 ? 'old' : 'attempt' }
    }
  }
  assert.equal((await submitTasks('confirmStopped', [job], api, { bulk: true }))[0].outcome, 'skipped')
  assert.equal(calls.length, 0)
  assert.equal((await submitTasks('confirmStopped', [job], api))[0].outcome, 'failed')
  assert.equal((await submitTasks('confirmStopped', [job], api))[0].outcome, 'accepted')
  assert.deepEqual(calls[0], {
    path: '/api/postprocess/tasks/worker/confirm-stopped',
    body: { job_id: 'attempt', confirmed: true }
  })
})
