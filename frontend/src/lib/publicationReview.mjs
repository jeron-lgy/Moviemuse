export function reviewGroup(row, state) {
  if (row.archived || row.result === 'archived') return 'archived'
  if (row.result === 'verified' || row.result === 'missing') return row.result
  if (row.result === 'ready' && row.eligible && state !== 'stopped') return 'ready'
  return 'pending'
}

export function reviewScope(plan, filter, search, selected) {
  const rows = plan?.rows || []
  const extended = plan?.extended === true
  const counts = { ready: 0, missing: 0, pending: 0, verified: 0, archived: 0 }
  const archivable = rows.filter(row => row.archivable && reviewGroup(row) !== 'archived')
  const query = search.trim().toLowerCase()
  const visible = rows.filter(row => {
    const group = reviewGroup(row, plan.state)
    counts[group]++
    if (filter === 'archivable') {
      if (!archivable.includes(row)) return false
    } else if (filter ? group !== filter : group === 'archived') return false
    return !query || [row.av_id, row.task_id, row.job_id].some(id => id?.toLowerCase().includes(query))
  })
  const selectable = extended && plan.state === 'preview' && !plan.automatic ? visible.filter(row => {
    const group = reviewGroup(row, plan.state)
    return group === 'archived' || group === 'ready' || row.archivable
  }) : []
  const checked = selectable.filter(row => selected.includes(row.job_id))
  const valid = checked.length === selected.length && new Set(selected).size === selected.length
  // Older controllers always start every eligible item, regardless of the display filter.
  const scope = !extended ? rows : !valid ? [] : selected.length ? checked : visible
  const ready = scope.filter(row => reviewGroup(row, plan.state) === 'ready')
  const bytes = ready.reduce((sum, row) => sum + row.size, 0)
  return {
    counts, visible, selectable, checked, ready, valid, archivable: archivable.length,
    outstanding: counts.ready + counts.missing + counts.pending,
    size: bytes >= 1073741824 ? (bytes / 1073741824).toFixed(2) + ' GiB' : (bytes / 1048576).toFixed(2) + ' MiB'
  }
}

export function reviewDecision(plan, action, scope) {
  if (plan?.state !== 'preview' || plan.automatic || !plan.token || !plan.approval || !scope.valid) return null
  const { ready, checked, size } = scope
  const body = { action, token: plan.token, approval: plan.approval, confirmed: true }
  const lines = []
  let targets
  if (action === 'start') {
    if (!ready.length || (plan.paused && !plan.extended)) return null
    targets = ready
    lines.push(`逐个读取 ${ready.length} 份成品（约 ${size}），比对 SHA-256。仅更新内容一致的回执，保留原始记录。`)
    if (checked.length > ready.length) lines.push(`另有 ${checked.length - ready.length} 条选中记录无法核对，本次跳过。`)
    if (plan.paused) {
      body.allow_paused = true
      lines.push('仅授权本次核对。算力端保持暂停，不接单、不交接或清理工作副本。')
    }
  } else {
    if (!plan.extended || !checked.length) return null
    targets = checked
    if (action === 'archive' && checked.every(row => row.archivable && reviewGroup(row) !== 'archived')) {
      lines.push(`忽略并归档选中的 ${checked.length} 条提醒？可在“已归档”中撤销。不会标记为核对通过。`)
      const missing = checked.filter(row => row.active_missing).length
      if (missing) lines.push(`其中 ${missing} 条成品缺失，媒体库仍登记为有效版本。归档不会修复缺失，请另行核查。`)
    } else if (action === 'restore' && checked.every(row => reviewGroup(row) === 'archived')) {
      lines.push(`撤销选中 ${checked.length} 条记录的归档？系统将重新检查是否需要提醒。`)
    } else return null
    lines.push('不更改媒体文件、任务或版本。')
  }
  const ids = targets.map(row => row.job_id)
  if (ids.some(id => !id) || new Set(ids).size !== ids.length) return null
  if (plan.extended) body.ids = ids
  const names = targets.slice(0, 8).map(row => row.av_id || row.task_id || row.job_id).join('、')
  lines.push('', names + (targets.length > 8 ? ` 等 ${targets.length} 条` : ''), '', '确认继续？')
  return { body, message: lines.join('\n') }
}
