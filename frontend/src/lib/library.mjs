export const kinds = {exact:'完全重复', transcode:'原片与转码', parts:'疑似分段 / 特典', other:'其他版本'}
export const prefs = { subtitle:'中文字幕优先', resolution:'高分辨率优先', verified:'已验收成品优先' }
export const modes = { duplicates:'整理重复版本', playback:'仅回收播放版', source:'保留成品，清理原片和种子', all:'整部清理，含原片和种子' }
export const modeHelp = {
  duplicates:'仅回收标记的版本和配套文件。每组至少保留一份，做种和分段文件受保护。',
  playback:'仅处理下方勾选的播放文件及配套文件。保留独立原片、种子和订阅。',
  source:'保留播放版。核对独立原片、工作副本及配套文件，备份并移除关联种子。',
  all:'核对全部所选版本、原片、工作副本、配套文件、种子和订阅。无法确认的项目会跳过。'
}
export const events = { recycled:'已回收', restored:'已恢复', purged:'已彻底删除', review:'回收中断', preparing:'准备回收', restoring:'恢复中', purging:'正在删除', automatic:'Jellyfin 联动', block:'加入不再下载', unblock:'解除下载限制', dismiss:'忽略删除', remember:'加入保留名单', forget:'解除保留', preference:'保留偏好' }
export const size = n => n >= 2**30 ? (n/2**30).toFixed(2)+' GiB' : n >= 2**20 ? (n/2**20).toFixed(1)+' MiB' : (n || 0)+' B'
export const date = n => n ? new Date(n*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无记录'
export const filename = p => p.split(/[\\/]/).pop()
export const dir = p => p.slice(0,p.length-filename(p).length-1)
export function editionName(v) {
  const resolution = v.height >= 2100 ? '4K' : v.height ? v.height+'p' : ''
  return [resolution, v.codec?.toUpperCase()].filter(Boolean).join(' · ')
}

export function seedLabel(state) {
  if (['uploading','forcedUP'].includes(state)) return '做种中'
  if (state==='stalledUP') return '做种待连接'
  if (state==='queuedUP') return '做种排队中'
  if (/^(paused|stopped)/.test(state)) return '已停止'
  if (/^checking/.test(state)) return '校验中'
  return ({missing:'未找到种子',changed:'保存位置有变化',unknown:'暂无法读取',error:'任务异常',
    missingFiles:'文件缺失',downloading:'下载中'})[state] || '状态待核对'
}

export function restorePrompt(row) {
  const parts = ['按原路径恢复文件'+(row.unsubscribe?'和订阅':'')+'？']
  if(row.hash) parts.push('恢复种子并校验已有数据，保持停止，不自动下载或做种。')
  if(row.block) parts.push('撤销本次设置的下载限制。')
  if(row.subtitles?.length) parts.push('撤回本次新增且未修改的字幕副本，已有和编辑过的字幕会保留。')
  return parts.join('\n')
}

export function features(f) {
  return [...new Set([f.codec?.toUpperCase(), f.resolution, f.subtitle, f.standard && '标准库', f.seeding && 'qB 做种',
    f.busy && '任务占用', f.nlink>1 && '硬链接', f.favorite && '收藏', f.watched && '已看', f.playProgress && '有续播进度', ...(f.roles || [])].filter(Boolean))]
}
function needsReview(file) {
  if (file.metadata?.conflict) return true
  if (file.source_recycled) return false
  if (file.blocked) return true
  return file.playback_role!=='archived' && ((!file.original && file.binding==='历史转码记录') ||
    /不符|冲突|已变化|多个历史|不可访问/.test(file.reason||''))
}
export function workList(data, scan) {
  const works = new Map()
  const remembered = new Set((data.remembered || []).filter(r=>r.valid).map(r=>r.key))
  const changed = new Set(scan.changed_paths || [])
  for(const f of data.items) {
    if (f.physical && f.physical !== f.path) continue
    if (!works.has(f.work)) works.set(f.work, { key:f.work, version:f.version, files:[], kinds:f.kinds || [], remembered:remembered.has(f.work) })
    works.get(f.work).files.push(f)
  }
  return Array.from(works.values(), g=>{
    g.files.sort((a,b)=>a.path.localeCompare(b.path))
    const first=g.files.find(f=>f.ids.length && !f.seeding) || g.files[0]
    g.cover=first
    g.code=first.playback_av || first.number || first.av || filename(first.path)
    g.title=first.name || first.scan_title || g.code
    g.date=g.files.reduce((v,f)=>f.date>v?f.date:v,'')
    g.bytes=g.files.reduce((s,f)=>s+f.size,0)
    g.duplicate=g.files.length>1
    g.pending=!!first.pending
    g.conflict=g.files.some(needsReview)
    g.empty=!g.pending && g.files.some(f=>!f.size)
    g.attention=g.pending || g.conflict || g.empty
    g.status=g.pending?'播放版已移除':g.empty?'空文件':g.conflict?'关联待核对':g.remembered?'已保留多版':g.duplicate?'重复版本':first.ids.length?'已入库':'本地文件'
    if(!g.attention && !g.remembered && !g.duplicate){
      if(first.source_recycled)g.status='原片已回收'
      if(first.upgrade_state==='processing')g.status='旧版可播 · 正在洗版'
      if(first.upgrade_state==='switching')g.status='正在确认新版'
    }
    g.changed=g.files.some(f=>changed.has(f.path))
    g.text=[g.code,g.title,...g.files.flatMap(f=>[f.name,f.path,f.av,f.original,f.history,f.hash,
      ...(f.previous_versions||[]).flatMap(v=>[v.path,v.source,v.hash]),...f.links])].join(' ').toLowerCase()
    return g
  })
}
export function byStatus(g, filter) {
  if(!filter) return true
  if(filter in kinds) return g.kinds.includes(filter)
  if(filter==='local') return !g.pending && !g.files.some(f=>f.ids.length)
  if(filter==='unseen') return g.files.some(f=>f.ids.length && !f.watched)
  if(filter==='hardlink') return g.files.some(f=>f.nlink>1)
  if(filter==='history')return g.files.some(f=>f.history || f.previous_versions?.length)
  if(filter==='nosub') return g.files.some(f=>!f.subtitle)
  return !!g[filter] || g.files.some(f=>!!f[filter])
}
// Explain what changes in the playable copies, without altering the user's picks.
export function versionDifference(drop, retained) {
  const playback = retained.filter(row => !row.seeding)
  const keep = playback.length ? playback : retained
  if (!keep.length) return ''
  const notes = []
  if (drop.height && keep.every(row => row.height && row.height < drop.height)) {
    notes.push('分辨率降低 ' + drop.height + 'p → ' + Math.max(...keep.map(row => row.height)) + 'p')
  }
  if (drop.subtitle && !keep.some(row => row.subtitle)) notes.push('保留版未识别到中文字幕')
  const codec = (row) => ({ avc: 'h264', h265: 'hevc' })[row.codec?.toLowerCase()] || row.codec?.toLowerCase()
  if (codec(drop) && keep.every(row => codec(row) && codec(row) !== codec(drop))) {
    notes.push('编码不同，体积不能直接比较画质')
  }
  return notes.join(' · ')
}

export function toggleDirectory(paths,path){
  if(paths.includes(path))return paths.filter(p=>p!==path)
  const inside=(child,parent)=>child.startsWith(parent+'/')||child.startsWith(parent+'\\')
  return [...paths.filter(p=>!inside(path,p)&&!inside(p,path)),path]
}
export function validPlan(group,plan){
  if(!plan || !Array.isArray(plan.drop) || group.remembered)return false
  if(plan.drop.length===0)return true
  const keep=group.files.find(f=>f.key===plan.best)
  return !!keep?.size && !plan.drop.includes(keep.key) && new Set(plan.drop).size===plan.drop.length &&
    !group.pending && !group.empty && !group.conflict && !group.files.some(f=>f.source_recycled) &&
    !group.kinds.includes('parts') &&
    (!group.kinds.includes('transcode') || (keep.playback_role==='playback' && group.files.some(f=>f.seeding && !plan.drop.includes(f.key)))) &&
    plan.drop.every(key=>group.files.some(f=>f.key===key && !f.protected && !f.watched && !f.favorite &&
      (!f.playProgress || (keep.playProgress && plan.priority?.[key])) &&
      !f.subscribed && !f.seeding && !f.busy && !f.shared && !(f.nlink>1) &&
      ((keep.sha256 && f.size===keep.size && f.sha256===keep.sha256) ||
        (plan.priority?.[key] && plan.labels?.[key] && plan.labels?.[keep.key]))))
}
export function targets(groups, mode, decisions) {
  return groups.flatMap(g=>{
    if (mode==='duplicates') return g.files.filter(f=>decisions[g.key]?.includes(f.key))
    if (mode==='source') return g.files.filter(f=>!f.pending && !f.source_recycled && (f.original||f.standard||f.nlink>1))
    if(mode==='playback' || mode==='subtitle') return g.files.filter(f=>!f.pending)
    return g.files
  })
}
export function tally(items) {
  const files=items.flatMap(i=>i.files)
  const count=role=>files.filter(f=>f.role===role).length
  return {play:count('播放版'), raw:count('做种原片'), copies:count('转码副本'), side:count('配套文件'),
    seeds:new Set(items.map(i=>i.hash).filter(Boolean)).size, subscriptions:items.filter(i=>i.unsubscribe).length,
    blocks:new Set(items.filter(i=>i.block).map(i=>i.av)).size, bytes:files.reduce((s,f)=>s+f.size,0)}
}
