export const tiers = [
  { key: 'A', name: '仅校正状态', action: 'align', submit: '校正状态',
    hint: '原 ID、路径和唯一 AV1 条目一致。只校正过时的等待信息，保留原下载凭据。' },
  { key: 'B', name: '同路径换 ID', action: 'rebind', submit: '更新条目 ID',
    hint: '旧 ID 已失效。核对同一路径的新 ID 后再选择，保留原入库时间和下载绑定。' },
  { key: 'C', name: '跨目录关联', action: 'relocate', submit: '更新播放关联',
    hint: '已找到其他目录的 AV1。请先核对原路径，再决定是否更改 MovieMuse 的 ID 和路径引用。' },
  { key: 'D', name: '保留原关联', hint: '原关联仍然有效。仅展示已有任务或其他版本，不修改记录。' },
  { key: 'E', name: '版本核对', action: 'choose',
    hint: '可选择的条目支持逐片确认。暂缓项会保留原关联，需先核对冲突。' }
]

export function visibleHistory(rows, tier, search, mode = '') {
  const normalize = text => text.normalize('NFKC').toUpperCase().replace(/[\s_-]+/g, '')
  const query = normalize(search)
  return rows.filter(r => r.tier === tier && normalize(r.id).includes(query) &&
    (tier !== 'E' || !mode || r.action === mode))
}

export function defaultTier(rows, requested, query) {
  const hit = query && rows.find(r => r.id === query)
  if (hit?.tier) return hit.tier
  if (tiers.some(t => t.key === requested)) return requested
  for (const key of ['A', 'B', 'C', 'E']) {
    if (rows.some(r => r.tier === key && r.action !== 'keep')) return key
  }
  return rows.find(r => r.tier)?.tier || 'A'
}

export function candidateFor(entry, key = entry?.target) {
  return entry?.options?.find(o => key && o.key === key && !o.blocked)
}

export function manualDecision(plan, draft) {
  if (!plan?.token || !draft.size) return null
  const entries = []
  for (const [id, key] of draft) {
    const row = plan.subscriptions.find(r => r.id === id)
    if (row?.tier !== 'E' || row.action !== 'choose' || !key) return null
    const option = candidateFor(row, key)
    if (!option) return null
    entries.push({ row, option })
  }
  return {
    entries,
    body: { action: 'choose', token: plan.token, confirmed: true,
      ids: [...draft.keys()], targets: Object.fromEntries(draft) }
  }
}

export function historyDecision(plan, tier, visible, selected) {
  const mode = tiers.find(t => t.key === tier)
  if (tier === 'E' || !mode?.action || !plan?.token) return null
  const ids = selected
  if (!ids.length || new Set(ids).size !== ids.length) return null
  const targets = {}
  const lines = []
  for (const id of ids) {
    const item = plan.subscriptions.find(r => r.id === id)
    if (!item || !visible.includes(item) || item.action !== mode.action || item.tier !== tier) return null
    if (tier === 'A') {
      lines.push(item.id)
    } else {
      const option = candidateFor(item)
      if (!option) return null
      targets[id] = option.key
      lines.push(item.id + '　' + (item.original_ref || '未关联') + ' → ' + option.ref)
    }
  }
  const body = { action: mode.action, token: plan.token, confirmed: true, ids: [...ids] }
  if (tier !== 'A') body.targets = targets
  const note = tier === 'A' ? '只更新开发版订阅的下载状态和提示。' :
    '只更新 MovieMuse 的播放关联及对应状态。不会迁移 Jellyfin 的观看进度和收藏。'
  const message = [mode.submit + ' · ' + ids.length + ' 条', note,
    '不会修改 qB 任务、移动文件、触发下载、发送入库通知或启动洗版。', '',
    lines.join(tier === 'A' ? '、' : '\n'), '', '确认继续？'].join('\n')
  return { body, message }
}
