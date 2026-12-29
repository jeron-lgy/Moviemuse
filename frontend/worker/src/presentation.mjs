const states = {
  running: ['运行中', 'running'],
  translating: ['翻译中', 'running'],
  cancelling: ['正在取消', 'running'],
  queued: ['排队中', 'waiting'],
  waiting: ['排队中', 'waiting'],
  translation_queued: ['等待翻译', 'waiting'],
  worker_done: ['本机转码完成', 'completed'],
  completed: ['已完成', 'completed'],
  done: ['已完成', 'completed'],
  success: ['已完成', 'completed'],
  unconfirmed: ['成品待核对', 'unconfirmed'],
  archived: ['核对已归档', 'archived'],
  failed: ['失败', 'failed'],
  error: ['失败', 'failed'],
  cancelled: ['已取消', 'cancelled']
}

export function activity(item) {
  const [label, group] = states[item.status] || [item.status || '未知', 'unknown']
  const progress = ['waiting', 'unconfirmed', 'archived'].includes(group) ? null : percent(item.progress)
  return { ...item, group, label: item.status_label || label, progressText: progress }
}

// The admission switch and controller sync can change independently of the last scan.
export function environment(status, scanning = false) {
  const scan = status.readiness || {}
  const enabled = status.compute_enabled !== false
  const synced = Boolean(status.controller_synced_at)
  const checks = (scan.checks || []).map(check => {
    if (enabled && check.skipped === 'paused') return {
      ...check, summary: '暂停期间未测试输出权限，可重新体检', action: ''
    }
    if (check.id === 'compute') return {
      ...check, status: enabled ? 'pass' : 'warning', summary: enabled ? '接单已开启' : '已暂停接单'
    }
    if (check.id === 'controller') return {
      ...check, status: synced ? 'pass' : 'warning', summary: synced ? '已同步控制端配置' : '尚未收到控制端配置'
    }
    return check
  })
  const problems = checks.filter(c => c.id !== 'compute' && c.status !== 'pass' && (enabled || !c.skipped))
  const issue = problems.find(c => c.id === scan.next_action?.check_id)
    || problems.find(c => c.status === 'fail') || problems[0]
  const checking = scanning || scan.status === 'checking'
  let label = '环境正常'
  if (checking) label = '正在体检'
  else if (problems.length) label = `有 ${problems.length} 项需处理`
  else if (!checks.length) label = '等待体检'
  return { checks, issue, checking, label, healthy: !checking && checks.length > 0 && !issue }
}

export function overviewState(status, jobs, health) {
  const running = jobs.filter(j => j.group === 'running')
  const waiting = jobs.filter(j => j.group === 'waiting')
  const busy = running.length + waiting.length > 0
  const paused = status.compute_enabled === false
  const pairing = status.pairing?.paired === false
  const queue = waiting.length ? `本机排队 ${waiting.length} 项` : '本机无排队任务'
  const checked = health.healthy && !pairing && status.controller_synced_at
  let title = running.length ? `正在处理 ${running.length} 个任务` : waiting.length ? '任务排队中' : '等待新任务'
  let note = checked ? '正在接单' : health.label
  if (pairing) {
    if (!busy) title = '等待控制端配对'
    note = '请在 MovieMuse 控制端连接本机'
  } else if (health.issue && !health.checking) {
    if (!busy) title = health.issue.label + '需要检查'
    note = health.issue.summary
  } else if (!status.controller_synced_at) {
    note = '等待控制端同步配置'
  }
  if (paused) {
    title = '已暂停接单'
    note = busy ? `${running.length} 项运行中，已接收的任务继续处理` : '暂停接收新任务、交接和清理工作副本'
  }
  const tone = paused || (health.issue && !pairing && !health.checking) ? 'warning' : checked ? 'success' : 'info'
  return { title, note: pairing || (paused && !busy) ? note : note + ' · ' + queue, tone, running, waiting, busy, paused, pairing }
}

export function guidance(check) {
  const tips = {
    controller: '请在控制端核对连接和路径映射，检查 Windows 共享目录权限后重新体检。',
    driver: '请安装或更新 NVIDIA 驱动，完成后重新体检。',
    ffmpeg: '请将支持 NVENC 的 FFmpeg 和 ffprobe 加入 PATH，重启客户端后重新体检。',
    models: '请检查控制端指定的模型，下载或修复后重新体检。',
    gpu_runtime: '请检查 NVIDIA 运行环境，安装后重新打开客户端。'
  }
  return tips[check.action] || '请在「模型与环境」中查看检测结果。'
}

export function percent(value) {
  return Math.min(100, Math.max(0, Math.round(Number(value) || 0))) + '%'
}

export function bytes(value, digits = 1) {
  const n = Number(value)
  if (!n || n < 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const unit = Math.min(Math.floor(Math.log(n) / Math.log(1024)), units.length - 1)
  return (n / 1024 ** unit).toFixed(digits) + ' ' + units[unit]
}

export function dateTime(value) {
  return value ? new Date(value * 1000).toLocaleString('zh-CN', { hour12: false }).replaceAll('/', '-') : '—'
}

export function duration(value) {
  const seconds = Math.max(0, Math.floor(value))
  if (!Number.isFinite(seconds)) return '—'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor(seconds / 60) % 60
  if (h) return `${h} 小时 ${m} 分`
  return (m ? m + ' 分 ' : '') + seconds % 60 + ' 秒'
}

export function elapsed(item, now) {
  if (item.group === 'waiting' || !item.started_at) return '—'
  const end = item.finished_at || (item.group === 'running' ? now : item.updated_at)
  return end ? duration(end - item.started_at) : '—'
}
