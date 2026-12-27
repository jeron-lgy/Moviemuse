const reasons = {
  same_av_conflict: '同番号有多条任务，请核对后再运行',
  not_found: '任务不存在',
  not_runnable: '当前状态不可运行',
  status_changed: '任务状态已变化',
  missing_input_waiting_qb: '等待 qB 下载或回写路径',
  missing_input_no_torrent: '等待输入文件',
  concurrency_full: '并发已满，保留在队列中',
  worker_incompatible: '两端协议或能力不兼容，请核对控制端和接收端版本',
  worker_offline: '算力端离线，等待重新连接',
  worker_paused: '算力端已暂停接收新任务',
  worker_ack_pending: '派发回执中断，等待核对算力端任务，请勿重复提交',
  waiting_worker: '等待算力端',
  waiting_input: '等待输入文件',
  ready_to_run: '已回到可执行队列',
  torrent_pushed: '等待 qB 下载',
  downloading: '等待下载完成'
}

function result(job, outcome, message = '') {
  return { job, outcome, message }
}

function classify(job, payload) {
  const item = payload.dispatch || payload.download_result || payload.job || payload
  const status = item.status
  const error = item.error || payload.error
  const detail = error || item.message || item.validation?.reason || payload.task?.error_message
  if (error || item.outcome === 'failed' || ['failed', 'error', 'not_found', 'dedupe_error', 'conflict', 'expired', 'cancelled'].includes(status)) {
    return result(job, 'failed', detail || '任务执行失败')
  }
  if (item.outcome === 'skipped' || ['skipped', 'ignored', 'in_library'].includes(status)) {
    return result(job, 'skipped', reasons[item.reason] || item.message || '任务状态已变化')
  }
  if (item.outcome === 'waiting' || item.reason === 'worker_ack_pending' || reasons[status]) {
    return result(job, 'waiting', reasons[item.reason] || reasons[status] || '等待执行')
  }
  if (item.outcome === 'accepted' || ['sent_to_worker', 'subtitle_processing', 'completed', 'queued', 'running',
    'translating', 'sent', 'exists', 'ok', 'reused'].includes(status)) {
    return result(job, 'accepted', payload.translation_only ? '已复用原文字幕，只重新执行翻译。' : '')
  }
  return result(job, 'failed', detail || '未收到明确的任务结果，请刷新核对')
}

async function submitOne(action, job, { postJson, deleteJson }) {
  const path = job.sourceType === 'postprocess'
    ? `/api/postprocess/tasks/${encodeURIComponent(job.rawId)}`
    : `/api/subtitle/jobs/${encodeURIComponent(job.fileId)}`
  if (action === 'confirmStopped') {
    const response = await postJson(`${path}/confirm-stopped`, { job_id: job.cancelReviewJobId, confirmed: true })
    if (response.confirmation !== 'manual' || response.job_id !== job.cancelReviewJobId) {
      return result(job, 'failed', '未确认本次执行，请刷新后核对。')
    }
    return result(job, 'accepted', '已记录人工核对结果，任务记录和文件已保留。')
  }
  if (action === 'retry' || action === 'run') {
    if (action === 'retry' && job.sourceType === 'postprocess' && job.retryRecognition) {
      return classify(job, await postJson(`${path}/recognize-subtitles`, {}))
    }
    return classify(job, await postJson(`${path}/${action}`, {}))
  }
  if (action === 'cancel' || job.cancelBeforeDelete) {
    const response = await postJson(`${path}/cancel`, {})
    const expected = job.repairingSubtitle ? 'completed' : job.sourceType === 'subtitle' ? 'cancelled' : 'ignored'
    if (job.canCancelTranscode && response.worker_cancel_confirmed !== true) {
      return result(job, 'failed', response.message || '尚未确认转码已停止，已保留记录。')
    }
    if (response.status !== expected || response.worker_cancel_confirmed === false) {
      return result(job, 'failed', response.worker_cancel_confirmed === false
        ? '已停止接收补做结果，算力端尚未确认取消，已保留记录。'
        : response.message || '未确认取消，已保留记录。')
    }
    if (action === 'cancel') return result(job, 'accepted', job.canCancelTranscode
      ? '已确认转码停止，任务记录和已有文件已保留。' : '字幕补做已取消，已入库的视频保持不变。')
  }
  if (action !== 'delete') throw new Error('不支持的操作')
  const response = await deleteJson(path)
  if (response.status !== 'ok' || !response.deleted) {
    return result(job, 'failed', response.message || '未确认删除，请刷新核对')
  }
  return result(job, 'accepted')
}

export async function submitTasks(action, jobs, api, { bulk = false } = {}) {
  const eligible = (job) => {
    if (action === 'retry') return job.canRetry
    if (action === 'run') return job.canRun
    if (action === 'confirmStopped') return !bulk && jobs.length === 1 && !!job.cancelReviewJobId
    if (action === 'cancel') return job.repairingSubtitle || job.canCancelTranscode
    return action === 'delete'
  }
  const results = []
  const runnable = jobs.filter(eligible)
  let batch
  if (bulk && action === 'run' && runnable.length) {
    try {
      const payload = await api.postJson('/api/postprocess/tasks/run-selected', { task_ids: runnable.map(job => job.rawId) })
      batch = new Map(payload.results.map(item => [item.task_id, item]))
    } catch (error) {
      const message = error instanceof TypeError ? '未收到逐项结果，请刷新核对' : error.message
      batch = new Map(runnable.map(job => [job.rawId, { outcome: 'failed', error: message }]))
    }
  }
  for (const job of jobs) {
    if (!eligible(job)) {
      results.push(result(job, 'skipped', action === 'retry' ? '当前状态不可重试' : '当前状态不支持此操作'))
      continue
    }
    try {
      results.push(batch ? classify(job, batch.get(job.rawId) || {}) : await submitOne(action, job, api))
    } catch (error) {
      results.push(result(job, 'failed', error.message || '请求失败，请刷新核对'))
    }
  }
  return results
}

export function taskReport(action, results, selectedIds) {
  const labels = { accepted: action === 'delete' ? '已删除' : action === 'cancel' ? '已取消' : '已受理',
    waiting: '留队', skipped: '跳过', failed: '失败' }
  const counts = { accepted: 0, waiting: 0, skipped: 0, failed: 0 }
  const details = []
  for (const { job, outcome, message } of results) {
    counts[outcome]++
    if (outcome === 'accepted' || outcome === 'waiting') selectedIds.delete(job.id)
    if (outcome !== 'accepted') details.push(`${job.title}（${job.rawId || job.fileId}） · ${labels[outcome]} · ${message}`)
  }
  const summary = Object.keys(counts).filter(key => counts[key]).map(key => `${labels[key]} ${counts[key]}`).join('，')
  return {
    summary: results.length === 1 && results[0].outcome === 'accepted' && results[0].message
      ? results[0].message : `${{ pause: '暂停', archive: '归档', restore: '恢复', run: '运行', retry: '重试', delete: '删除', cancel: '取消', confirmStopped: '核对停止' }[action]}共 ${results.length} 项，${summary}。`,
    failed: counts.failed > 0,
    details
  }
}
