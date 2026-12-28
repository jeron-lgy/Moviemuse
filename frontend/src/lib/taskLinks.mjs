// A focus is a read-only filter across all task groups. Never select matching rows.
export function taskLink(item) {
  const focus = item.standard_task_id ? 'postprocess:' + item.standard_task_id : 'av:' + item.id
  return { path: '/subtitles', query: { focus } }
}

export function subtitleLink(result, files) {
  const ids = result.job_ids || []
  if (!result.submitted) return null
  const exact = ids.length === result.submitted && ids.every(id => id && !String(id).includes(','))
  const focus = exact ? 'subtitle:' + ids.join(',') : 'files:' + files.map(f => f.key).join(',')
  return { path: '/subtitles', query: focus.length <= 4096 ? { focus } : { origin: 'subtitle' } }
}

export function focusLabel(focus) {
  if (focus.startsWith('av:')) return focus.slice(3) + ' 的相关任务'
  if (focus.startsWith('files:')) return '所选文件的字幕任务'
  return focus.startsWith('subtitle:') ? '本次提交的字幕任务' : '关联任务'
}

export function resumeUrl(av, taskId) {
  return '/api/subscriptions/av/' + encodeURIComponent(av) + '/standard-resume' +
    (taskId ? '?task_id=' + encodeURIComponent(taskId) : '')
}
