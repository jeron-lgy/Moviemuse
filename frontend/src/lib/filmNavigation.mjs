export const subscriptionTabs = [['all', '全部'], ['waiting', '待资源'], ['active', '进行中'], ['library', '已入库']]

export function inLibrary(item) {
  return item.presentation?.key === 'library' || item.display_status === 'in_library' ||
    !!((item.library_status === 'in_library' || item.status === 'in_library') &&
      (item.library_confirmed_at || item.jellyfin_item_id))
}

export function matchesTab(item, tab) {
  const key = item.presentation?.key
  if (tab === 'library') {
    // A newer review supersedes the saved library flag, except when an upgrade paused.
    if (key === 'review' && !item.standard_progress?.upgrade && item.wash?.status !== 'error') return false
    return inLibrary(item)
  }
  if (tab === 'active') return ['downloading', 'original', 'washing'].includes(key) ||
    !!item.standard_phase && !['checking', 'done', 'skipped'].includes(item.standard_phase)
  return tab === 'all' || key === tab
}

export function filmLink(item) {
  const play = item.standard_item_id || item.jellyfin_item_id
  return { path: '/library', query: { film: item.id, ...(play ? { play } : {}) } }
}

export function reviewLink(av, tier) {
  return { path: '/library', query: { review: /^[A-E]$/.test(tier) ? tier : '1', ...(av ? { av } : {}) } }
}

export const auditFilters = {
  verified: '已核实播放', version: '版本不一致', missing: '原文件缺失',
  transcode: '待转码', subtitle: '未识别中文字幕'
}

export function matchesAudit(item, key) {
  const view = item.presentation || {}
  if (key === 'verified') return view.audit_code === 'ok'
  if (key === 'transcode' || key === 'subtitle') return view.audit_code === 'ok' && !!view['needs_' + key]
  return view.audit_code === key
}

// Only resolve one exact association. Missing and stale records never become file selections.
export function findFilm(works, number, play = '', rows = works.flatMap(g => g.files)) {
  if (play) {
    const exact = rows.filter(f => f.ids.includes(play))
    if (exact.length !== 1) return null
    const file = exact[0]
    if (file.playback_av ? file.playback_av !== number : ![file.av, file.number].includes(number)) return null
    return works.find(g => g.key === file.work) || null
  }
  const matches = works.filter(g => g.files.some(f => f.av === number || f.number === number))
  return matches.length === 1 ? matches[0] : null
}

// Reuse the subscription's live task binding. A shared number alone cannot identify a playback version.
export function filmTask(group, rows, items) {
  if (!group) return null
  const ids = new Set(rows.filter(f => f.work === group.key).flatMap(f => f.ids))
  const matches = items.filter(item => {
    const play = item.standard_item_id || item.jellyfin_item_id
    return item.standard_phase && play && ids.has(play) && findFilm([group], item.id, play, rows)
  })
  if (matches.length > 1) return null
  const bound = rows.filter(f => f.work === group.key && f.ids.length === 1 &&
    (f.upgrade_task || f.current_version?.task) && findFilm([group], f.av, f.ids[0], rows))
  if (bound.length !== 1) return matches[0] || null
  const file = bound[0]
  if (file.blocked && !file.source_recycled && file.upgrade_state !== 'held') return null
  const id = file.upgrade_task || file.current_version.task
  if (matches[0]?.standard_task_id === id) return matches[0]
  return { id:file.av, standard_phase:file.upgrade_state || 'done', standard_task_id:id,
    editionOnly:!matches.length, download_message:file.reason }
}

export function auditMatches(works, items, key) {
  const ids = new Map(), paths = new Map()
  function add(map, value, group) {
    if (value) map.set(value, map.has(value) && map.get(value) !== group ? null : group)
  }
  for (const g of works) for (const f of g.files) {
    for (const id of f.ids) add(ids, id, g.key)
    add(paths, f.path, g.key)
  }
  const linked = new Set(), missing = []
  for (const item of items) {
    if (!matchesAudit(item, key)) continue
    const group = item.jellyfin_item_id ? ids.get(item.jellyfin_item_id) : paths.get(item.jellyfin_path)
    if (group && (!item.jellyfin_path || paths.get(item.jellyfin_path) === group)) linked.add(group)
    else missing.push(item)
  }
  return { linked, missing }
}
