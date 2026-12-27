export const kinds = {exact:'完全重复', transcode:'原片与转码', parts:'疑似分段 / 特典', other:'其他版本'}
export const prefs = { subtitle:'中文字幕优先', resolution:'高分辨率优先', verified:'已验收成品优先' }
export const modes = { duplicates:'整理重复版本', playback:'仅回收播放版', source:'保留成品，清理原片和种子', all:'整部清理，含原片和种子' }
export const modeHelp = {
  duplicates:'仅回收标为待回收的副本和配套文件。每组至少保留一份，做种和分段文件受保护。',
  playback:'仅处理下方勾选的播放文件及配套文件。保留独立原片、种子和订阅。',
  source:'保留播放版。核对独立原片、工作副本及配套文件，备份并移除关联种子。',
  all:'核对全部所选版本、原片、工作副本、配套文件、种子和订阅。无法确认的项目会跳过。'
}
export const events = { recycled:'已回收', restored:'已恢复', purged:'已彻底删除', review:'回收中断', preparing:'准备回收', restoring:'恢复中', purging:'正在删除', automatic:'Jellyfin 联动', block:'加入不再下载', unblock:'解除下载限制', dismiss:'忽略删除', remember:'加入保留名单', forget:'解除保留', preference:'保留偏好' }
export const size = n => n >= 2**30 ? (n/2**30).toFixed(2)+' GiB' : n >= 2**20 ? (n/2**20).toFixed(1)+' MiB' : (n || 0)+' B'
export const date = n => n ? new Date(n*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无记录'
export const filename = p => p.split(/[\\/]/).pop()
export const dir = p => p.slice(0,p.length-filename(p).length-1)
export function features(f) {
  return [...new Set([f.codec?.toUpperCase(), f.resolution, f.subtitle, f.standard && '标准库', f.seeding && 'qB 做种',
    f.busy && '任务占用', f.nlink>1 && '硬链接', f.favorite && '收藏', f.watched && '已看', ...(f.roles || [])].filter(Boolean))]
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
    g.code=first.number || first.av || filename(first.path)
    g.title=first.name || first.scan_title || g.code
    g.date=g.files.reduce((v,f)=>f.date>v?f.date:v,'')
    g.bytes=g.files.reduce((s,f)=>s+f.size,0)
    g.duplicate=g.files.length>1
    g.pending=!!first.pending
    g.conflict=g.files.some(f=>f.blocked || (!f.original && f.binding==='历史转码记录') || /不符|冲突|已变化|多个历史|不可访问/.test(f.reason||''))
    g.empty=!g.pending && g.files.some(f=>!f.size)
    g.attention=g.pending || g.conflict || g.empty
    g.status=g.pending?'播放版已移除':g.empty?'空文件':g.conflict?'关联待核对':g.remembered?'已保留多版':g.duplicate?'重复版本':first.ids.length?'已入库':'本地文件'
    g.changed=g.files.some(f=>changed.has(f.path))
    g.text=[g.code,g.title,...g.files.flatMap(f=>[f.name,f.path,f.av,f.original,f.history,...f.links])].join(' ').toLowerCase()
    return g
  })
}
export function byStatus(g, filter) {
  if(!filter) return true
  if(filter in kinds) return g.kinds.includes(filter)
  if(filter==='local') return !g.pending && !g.files.some(f=>f.ids.length)
  if(filter==='unseen') return g.files.some(f=>f.ids.length && !f.watched)
  if(filter==='hardlink') return g.files.some(f=>f.nlink>1)
  if(filter==='nosub') return g.files.some(f=>!f.subtitle)
  return !!g[filter] || g.files.some(f=>!!f[filter])
}
function rank(f, pref) {
  const s = /中文|中字/.test(f.subtitle||'') ? 2 : f.subtitle ? 1 : 0
  const res=f.height || ({'8K':4320,'4K':2160}[f.resolution] || parseInt(f.resolution) || 0)
  const score={subtitle:s*1e6, resolution:res*100, verified:f.standard?1e5:0}
  return (f.protected?1e10:0) + (f.favorite||f.watched?1e9:0) + score[pref]*100 + Object.values(score).reduce((a,b)=>a+b,0)
}
export function suggestion(g,pref) {
  const drop = []
  let message='版本有差异，请对比后手动决定'
  if(g.remembered) return {drop,message:'保留名单 · 当前版本全部保留'}
  if(g.kinds.includes('parts')) return {drop,message:'疑似分段或特典，保留整组'}
  if(g.kinds.includes('transcode')) return {drop,message:'原片与转码成品用途不同，建议保留'}
  if(g.conflict || g.empty) return {drop,message:'关联或文件异常，先核对详情'}
  const sorted=[...g.files].sort((a,b)=>rank(b,pref)-rank(a,pref))
  const known=new Map()
  for(const f of sorted) {
    if(!f.sha256 || !f.size) continue
    const kept=known.get(f.sha256)
    if(!kept) known.set(f.sha256,f)
    else if(!f.protected && !f.watched && !f.favorite && !f.playProgress && !f.subtitle && kept.size===f.size) drop.push(f.key)
  }
  if(drop.length) message='视频完全一致，保留有字幕、受保护或排序靠前的版本。另核对封面与 NFO'
  else if(g.kinds.includes('exact')) message='存在字幕、观看记录或关联保护，请逐版核对'
  else if(sorted.length>1 && rank(sorted[0],pref)>rank(sorted[1],pref)) message='建议保留 '+filename(sorted[0].path)+' · '+(sorted[0].protected || (sorted[0].watched || sorted[0].favorite?'有观看或收藏记录':prefs[pref]))
  return {drop,message}
}
export function targets(groups, mode, decisions) {
  return groups.flatMap(g=>{
    if (mode==='duplicates') return g.files.filter(f=>decisions[g.key]?.includes(f.key))
    if (mode==='source') return g.files.filter(f=>!f.pending && (f.original||f.standard||f.nlink>1))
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
