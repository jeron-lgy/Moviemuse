export function standardDisplay(task, worker) {
  const progress = task?.standard_progress
  if (!Array.isArray(progress?.stages)) return {}
  const stages = progress.stages.map(stage => ({ ...stage }))
  const current = stages.find(stage => stage.key === progress.active)
  if (!current) return {}
  if (current.key === 'encode' && task.status === 'transcoding' && Number.isFinite(worker?.progress)
    && worker.progress >= 0 && worker.progress <= 1 && current.state === 'running') {
    current.percent = Math.min(99, Math.floor(worker.progress * 100))
  }
  const finished = progress.phase === 'done'
  const label = finished ? '已入库' : current.text
  const note = progress.message || ''
  const percent = current.percent
  return {
    title: task.av_id,
    phaseLabel: finished ? '入库' : current.name,
    statusLabel: label,
    progressDetail: note,
    progressPercent: percent ?? 0,
    progressLabel: percent == null ? '' : percent + '%',
    showProgress: percent != null,
    modelLabel: (progress.upgrade ? '洗版' : '标准库') + ' · ' + (task.target_codec || 'av1').toUpperCase(),
    stages,
    currentStage: current.key,
    canDelete: finished,
  }
}

export function standardNote(progress) {
  const current = progress?.stages?.find(s => s.key === progress.active)
  if (!current) return ''
  if (progress.phase === 'held') return progress.message
  const captions = progress.manual_subtitle_selection ? '简中可用，核对时未默认选中' : '字幕已识别'
  if (progress.phase === 'done') return 'AV1 已入库 · ' + captions
  const parts = []
  if (progress.final_subtitles) parts.push('AV1 可播 · ' + captions)
  else if (['commit', 'indexing'].includes(progress.phase)) parts.push('切换至 AV1')
  else if (progress.upgrade) parts.push('旧版可播')
  else if (progress.original_subtitles) parts.push('原片可播 · ' + captions)
  else if (progress.published) parts.push('原片可播 · 字幕已发布')
  else if (progress.original) parts.push('原片可播')
  parts.push(current.name + ' ' + current.text + (current.percent == null ? '' : ' ' + current.percent + '%'))
  return parts.join(' · ')
}
