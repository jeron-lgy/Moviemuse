export const groupNames = { current: '当前任务', review: '待处理', paused: '已暂停', history: '历史任务' }
export const filters = {
  current: { running: '运行中', waiting: '等待中' },
  review: { failed: '失败', blocked: '待核对' },
  paused: {},
  history: { completed: '已完成', skipped: '已跳过', archived: '已归档', cancelled: '已取消', detached: '已清理' }
}
export const originNames = { standard: '标准库', external_qb: '外部 qB', subscription: '订阅', subtitle: '独立字幕', wash: '洗版', wash_chinese: '中文洗版', wash_4k: '4K 洗版' }
export const decisionNames = { pause: '暂停', archive: '归档', restore: '恢复原状态', run: '运行', retry: '重试' }

export function eligible(job, action) {
  if (action === 'run') return job.canRun
  if (action === 'retry') return job.canRetry && !(job.sourceType === 'subtitle' && job.status === 'completed' && !job.partial)
  return job.actions.includes(action)
}

export function checkSelection(selected, fresh, action) {
  const latest = new Map(fresh.map(item => [item.id, item]))
  const valid = [], skipped = []
  for (const job of selected) {
    const now = latest.get(job.id)
    if (now && now.version === job.version && job.status === now.status && eligible(job, action) && eligible(now, action)) {
      valid.push(now)
    } else skipped.push({ job, outcome: 'skipped', message: '状态已变化或不适用' })
  }
  return { valid, skipped }
}
