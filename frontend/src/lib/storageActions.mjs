export function storageRows(report) {
  const rows = []
  for (const item of report.artifacts || []) {
    if (item.temporary?.state !== 'missing') {
      rows.push({ ...item, worker_id: report.worker_id, scope: 'worker', kind: 'temporary', file: item.temporary, path: item.temporary_path })
    }
    if (item.output?.state !== 'missing' && item.status !== 'worker_done') {
      rows.push({ ...item, worker_id: report.worker_id, scope: 'worker', kind: 'output', file: item.output, path: item.output_path })
    }
  }
  for (const item of report.products || []) {
    rows.push({ ...item, scope: 'controller', kind: 'output', file: item.output, path: item.output_path })
  }
  return rows
}

export function storageRequest(row, action, remote, confirm) {
  if (!row.file?.stamp || row.busy) return null
  if (action === 'clean') {
    if (row.scope !== 'worker' || row.kind !== 'temporary' || !row.can_clean) return null
    if (!confirm(`永久删除此临时文件？清理后无法恢复。\n${row.path}\n\n仅删除此文件，保留原视频和成品。`)) return null
  } else if (action === 'keep') {
    if (row.kind !== 'output' || (row.scope === 'worker' && row.temporary?.state !== 'missing')) return null
    if (!confirm(`确认保留此成品并结束本条核对？\n${row.path}\n\n不会入库、移动或删除文件。`)) return null
  } else if (action !== 'verify' || row.kind !== 'output') return null
  return {
    scope: row.scope, remote, action, job_id: row.id, task_id: row.task_id,
    ...(row.worker_id ? { worker_id: row.worker_id } : {}),
    artifact_id: row.artifact_id, stamp: row.file.stamp, confirmed: action !== 'verify'
  }
}
