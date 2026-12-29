<template>
  <section class="tasks-view">
    <PageHeader v-if="!embedded" kicker="系统" title="自动任务" description="集中维护订阅链路的定时任务，cron 修改在这里保存，单个任务可立即执行。">
      <template #actions>
        <BaseButton type="button" :disabled="isLoading" @click="refetch">刷新</BaseButton>
        <BaseButton variant="primary" type="button" :disabled="saving" @click="saveCrons">
          {{ saving ? '保存中' : '保存' }}
        </BaseButton>
      </template>
    </PageHeader>

    <NoticeBanner v-if="message" >{{ message }}</NoticeBanner>
    <NoticeBanner v-if="errorMessage" tone="error">{{ errorMessage }}</NoticeBanner>

    <BaseCard class="task-panel" >
      <div class="panel-head">
        <div>
          <h2>定时任务</h2>
          <p>保存后按计划更新。缓存维护与自动下载独立，启用女优轮询可能新增订阅。</p>
          <p v-if="controllerZone && controllerZone !== browserZone">
            计划按控制端时区 {{ controllerZone }} 执行。下次执行和最近记录按本机时区 {{ browserZone }} 显示。
          </p>
        </div>
        <span class="mm-pill">{{ tasks.length }} 个任务</span>
      </div>

      <div v-if="isLoading" class="empty">正在读取任务配置...</div>
      <div v-else-if="error" class="empty">任务配置读取失败：{{ error.message }}</div>
      <div v-else class="task-table">
        <div class="task-row head">
          <span>任务名称</span>
          <span>Cron 表达式</span>
          <span>下次执行</span>
          <span>最近执行</span>
          <span>说明</span>
          <span>操作</span>
        </div>
        <div v-for="task in tasks" :key="task.id" class="task-row">
          <div>
            <strong>{{ task.name }}</strong>
            <em>{{ task.id }}</em>
            <BaseSwitch v-if="task.switch" v-model="enabledEdits[task.id]" :aria-label="task.name + '定时执行'" label="定时执行" />
          </div>
          <input v-model.trim="cronEdits[task.id]" aria-label="cron">
          <span class="next-run" :class="{ invalid: nextRunPreviews[task.id]?.invalid }">
            {{ nextRunPreviews[task.id]?.label || '未设置' }}
            <em v-if="nextRunPreviews[task.id]?.detail">{{ nextRunPreviews[task.id].detail }}</em>
          </span>
          <span>{{ formatTime(task.last_run_at) }}
            <em v-if="task.running">正在执行</em>
            <em v-else-if="task.last_run_at">{{ resultLabel(task.last_result) }}</em>
            <em v-if="task.success_at && task.success_at !== task.last_run_at">上次成功 {{ formatTime(task.success_at) }}</em>
          </span>
          <p>{{ task.description }}</p>
          <BaseButton type="button" :disabled="task.running || !!runningId" @click="runTask(task)">
            {{ task.running || runningId === task.id ? '执行中' : '立即执行' }}
          </BaseButton>
        </div>
      </div>
      <div v-if="embedded" class="task-actions">
        <BaseButton type="button" :disabled="isLoading" @click="refetch">刷新</BaseButton>
        <BaseButton variant="primary" type="button" :disabled="saving" @click="saveCrons">
          {{ saving ? '保存中' : '保存' }}
        </BaseButton>
      </div>
    </BaseCard>

    <BaseCard class="result-panel" >
      <h2>最近执行结果</h2>
      <div v-if="recentResult" class="result-summary" :class="{ failed: recentResult.status === 'failed' }">
        <div class="summary-line">
          <strong>{{ taskName(recentResult.task_id) }}</strong>
          <span>{{ resultLabel(recentResult) }}</span>
          <em>{{ formatTime(recentResult.ran_at) }}</em>
        </div>
        <p v-for="line in recentResultLines" :key="line">{{ line }}</p>
      </div>
      <p v-else>还没有手动执行结果。</p>
    </BaseCard>
  </section>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { api, postJson } from '../lib/api'
import { BaseSwitch } from '../components/ui'

defineProps({
  embedded: {
    type: Boolean,
    default: false
  }
})

const cronKeys = {
  actress_poll: 'actress_cron',
  av_download: 'av_cron',
  wash_download: 'wash_cron',
  postprocess_qb: 'postprocess_cron',
  maker_refresh: 'maker_cron',
  ranking_refresh: 'ranking_cron',
  asset_maintenance: 'asset_cron'
}

const cronEdits = reactive({})
const enabledEdits = reactive({})
const saving = ref(false)
const runningId = ref('')
const message = ref('')
const errorMessage = ref('')
const lastResult = ref('')

const { data, dataUpdatedAt, isLoading, error, refetch } = useQuery({
  queryKey: ['subscription-tasks'],
  queryFn: () => api('/api/subscriptions/tasks'),
  staleTime: 10_000,
  refetchInterval: 10_000
})

const tasks = computed(() => Array.isArray(data.value?.tasks) ? data.value.tasks : [])
const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone
const controllerZone = computed(() => tasks.value[0]?.timezone)
const recentTaskResult = computed(() => {
  return tasks.value
    .map((task) => task.last_result || {})
    .filter((item) => item && item.ran_at)
    .sort((a, b) => Number(b.ran_at || 0) - Number(a.ran_at || 0))[0] || null
})
const recentResult = computed(() => lastResult.value || recentTaskResult.value)
const recentResultLines = computed(() => formatResultRecord(recentResult.value))
const nextRunPreviews = computed(() => {
  const previews = {}
  for (const task of tasks.value) {
    previews[task.id] = task.enabled === false
      ? { label: '已暂停', detail: '不会定时执行' }
      : nextRunPreview(task, dataUpdatedAt.value)
  }
  return previews
})

watch(tasks, (rows, previous = []) => {
  for (const task of rows) {
    const old = previous.find(v => v.id === task.id)
    if (!old || cronEdits[task.id] === old.cron) cronEdits[task.id] = task.cron || ''
    if (!old || enabledEdits[task.id] === old.enabled) enabledEdits[task.id] = task.enabled
  }
}, { immediate: true })

async function saveCrons() {
  saving.value = true
  message.value = ''
  errorMessage.value = ''
  try {
    const payload = {}
    for (const task of tasks.value) {
      const key = cronKeys[task.id]
      if (key && task.cron !== cronEdits[task.id]) {
        if (parseCronExpression(cronEdits[task.id]).status !== 'ok') throw new Error(task.name + ' 的执行时间无效')
        payload[key] = cronEdits[task.id]
      }
      if (task.switch && task.enabled !== enabledEdits[task.id]) payload[task.switch] = enabledEdits[task.id]
    }
    await postJson('/api/subscriptions/settings', payload)
    await refetch()
    message.value = '定时任务已保存'
  } catch (err) {
    errorMessage.value = err.message || '保存任务失败'
  } finally {
    saving.value = false
  }
}

async function runTask(task) {
  runningId.value = task.id
  message.value = ''
  errorMessage.value = ''
  lastResult.value = ''
  try {
    const payload = await postJson(`/api/subscriptions/tasks/${encodeURIComponent(task.id)}/run`, {})
    lastResult.value = {
      task_id: task.id,
      ran_at: Date.now() / 1000,
      status: payload.status || 'ok',
      result: payload.result || payload
    }
    const label = resultLabel(lastResult.value)
    if (label === '成功') message.value = `${task.name} 执行完成`
    else errorMessage.value = `${task.name} ${label}，请查看最近执行结果`
    await refetch()
  } catch (err) {
    errorMessage.value = err.message || `${task.name} 执行失败`
    await refetch()
  } finally {
    runningId.value = ''
  }
}

function resultLabel(record) {
  if (record?.status === 'failed') return '失败'
  if (record?.status === 'partial') return '部分失败'
  const errors = record?.result?.errors
  return (Array.isArray(errors) ? errors.length : Number(errors)) ? '部分失败' : '成功'
}

function formatTime(value) {
  const seconds = Number(value || 0)
  if (!seconds) return '暂无'
  return new Date(seconds * 1000).toLocaleString()
}

function nextRunPreview(task, now) {
  const expression = cronEdits[task.id] || ''
  const edited = expression !== task.cron
  if (!edited && task.next_run_at) {
    const date = new Date(task.next_run_at * 1000)
    return { label: formatNextRun(date), detail: relativeNextRun(date, now), invalid: false }
  }
  // Retain live previews for unsaved edits and compatibility with older controllers.
  const next = nextCronRun(expression)
  if (next.status === 'empty') return { label: '未设置', detail: '', invalid: true }
  if (next.status === 'invalid') return { label: '表达式无效', detail: '不会自动执行', invalid: true }
  if (next.status === 'not_found') return { label: '一年内无匹配', detail: '', invalid: true }
  return {
    label: formatNextRun(next.date),
    detail: (edited ? '本机试算 · ' : '') + relativeNextRun(next.date, now),
    invalid: false
  }
}

function nextCronRun(expression) {
  const parsed = parseCronExpression(expression)
  if (parsed.status !== 'ok') return parsed
  const now = new Date()
  const cursor = new Date(now)
  cursor.setSeconds(0, 0)
  cursor.setMinutes(cursor.getMinutes() + 1)
  const maxMinutes = 366 * 24 * 60
  for (let index = 0; index < maxMinutes; index += 1) {
    if (cronDateMatches(parsed, cursor)) return { status: 'ok', date: new Date(cursor) }
    cursor.setMinutes(cursor.getMinutes() + 1)
  }
  return { status: 'not_found' }
}

function parseCronExpression(expression) {
  const parts = String(expression || '').trim().split(/\s+/).filter(Boolean)
  if (!parts.length) return { status: 'empty' }
  if (parts.length !== 5) return { status: 'invalid' }
  const [minute, hour, day, month, weekday] = parts
  const fields = {
    minute: parseCronField(minute, 0, 59),
    hour: parseCronField(hour, 0, 23),
    day: parseCronField(day, 1, 31),
    month: parseCronField(month, 1, 12),
    weekday: parseCronField(weekday, 0, 6)
  }
  if (Object.values(fields).some((field) => !field)) return { status: 'invalid' }
  return { status: 'ok', ...fields }
}

function parseCronField(part, min, max) {
  if (part === '*') return { type: 'any' }
  if (part.includes(',')) {
    const values = part.split(',').map((item) => parseSingleCronValue(item.trim(), min, max))
    if (values.some((value) => value === null)) return null
    return { type: 'values', values: new Set(values) }
  }
  if (part.startsWith('*/')) {
    const step = Number(part.slice(2))
    if (!Number.isInteger(step) || step <= 0) return null
    return { type: 'step', step }
  }
  const value = parseSingleCronValue(part, min, max)
  if (value === null) return null
  return { type: 'values', values: new Set([value]) }
}

function parseSingleCronValue(value, min, max) {
  if (!/^\d+$/.test(value)) return null
  const number = Number(value)
  return number >= min && number <= max ? number : null
}

function cronDateMatches(parsed, date) {
  return cronFieldMatches(parsed.minute, date.getMinutes())
    && cronFieldMatches(parsed.hour, date.getHours())
    && cronFieldMatches(parsed.day, date.getDate())
    && cronFieldMatches(parsed.month, date.getMonth() + 1)
    && cronFieldMatches(parsed.weekday, backendWeekday(date))
}

function cronFieldMatches(field, value) {
  if (field.type === 'any') return true
  if (field.type === 'step') return value % field.step === 0
  return field.values.has(value)
}

function backendWeekday(date) {
  return (date.getDay() + 6) % 7
}

function formatNextRun(date) {
  const today = startOfDay(new Date())
  const target = startOfDay(date)
  const dayDiff = Math.round((target - today) / 86400000)
  const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (dayDiff === 0) return `今天 ${time}`
  if (dayDiff === 1) return `明天 ${time}`
  return date.toLocaleString([], { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function relativeNextRun(date, now) {
  const minutes = Math.max(1, Math.round((date.getTime() - (now || Date.now())) / 60000))
  if (minutes < 60) return `${minutes} 分钟后`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  if (hours < 24) return rest ? `${hours} 小时 ${rest} 分钟后` : `${hours} 小时后`
  const days = Math.floor(hours / 24)
  const hourRest = hours % 24
  return hourRest ? `${days} 天 ${hourRest} 小时后` : `${days} 天后`
}

function startOfDay(date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate())
}

function formatResultRecord(record) {
  if (!record?.result) return []
  const result = record.result || {}
  if (record.status === 'failed' && !Array.isArray(result.errors)) {
    return [
      `失败位置：${result.failed_at || result.task_id || record.task_id || '任务执行'}`,
      `失败原因：${result.error || result.message || '未知错误'}`
    ]
  }
  const taskId = record.task_id || result.task_id
  if (taskId === 'maker_refresh') return makerRefreshLines(result)
  if (taskId === 'ranking_refresh') return rankingRefreshLines(result)
  const lines = []
  const keys = [
    ['checked', '检查'],
    ['sent', '已推送'],
    ['not_found', '未找到'],
    ['errors', '错误'],
    ['expired', '已过期'],
    ['changed', '已更新'],
    ['refreshed_count', '已刷新'],
    ['error_count', '错误']
  ]
  for (const [key, label] of keys) {
    if (result[key] !== undefined) lines.push(`${label}：${result[key]}`)
  }
  if (Array.isArray(result.errors) && result.errors.length) {
    lines.push(...result.errors.slice(0, 5).map((item) => `失败：${item.name || item.id || item.task_id || '未知'} - ${item.error || item.reason || item.message || '未知原因'}`))
  }
  return lines.length ? lines : ['执行完成。']
}

function rankingRefreshLines(result) {
  const refreshed = Array.isArray(result.refreshed) ? result.refreshed : []
  const errors = Array.isArray(result.errors) ? result.errors : []
  const missing = refreshed.reduce((sum, item) => sum + Number(item.missing_covers || 0), 0)
  const lines = [`榜单：成功 ${refreshed.length} 个，失败 ${errors.length} 个，缺封面 ${missing} 张。`]
  for (const item of refreshed) {
    lines.push(`${item.label || item.kind || '榜单'}：${item.count ?? 0} 条，缺封面 ${item.missing_covers ?? 0}，耗时 ${item.elapsed ?? '-'}s`)
  }
  for (const item of errors) {
    lines.push(`失败：${item.label || item.kind || '榜单'} - ${item.error || '未知原因'}`)
  }
  return lines
}

function makerRefreshLines(result) {
  const refreshed = Array.isArray(result.refreshed) ? result.refreshed : []
  const errors = Array.isArray(result.errors) ? result.errors : []
  const partial = Number(result.partial_count || 0)
  const lines = [`厂牌更新成功 ${refreshed.length - partial} 个，部分更新 ${partial} 个，失败 ${errors.length} 个。`]
  for (const item of refreshed) {
    const ok = item.sources?.partial ? '部分页面未能更新' : item.first_screen_cache_ok ? '首屏已缓存' : '首屏缓存不足'
    lines.push(`${item.name || '未知厂牌'}：${ok}，番号 ${item.cached_listing ?? item.count ?? 0} 条，封面 ${item.cover_cached ?? 0}/${item.cover_checked ?? 0}，耗时 ${item.elapsed ?? '-'}s`)
    if (Number(item.cover_errors || 0) > 0) {
      lines.push(`${item.name || '未知厂牌'}：封面失败 ${item.cover_errors} 张`)
    }
  }
  for (const item of errors) {
    lines.push(`失败：${item.name || '未知厂牌'} - ${item.error || '未知原因'}`)
  }
  return lines
}

function taskName(taskId) {
  return tasks.value.find((task) => task.id === taskId)?.name || taskId || '定时任务'
}
</script>

<style scoped>
.tasks-view {
  display: grid;
  gap: 24px;
}

.eyebrow {
  margin: 0 0 6px;
  color: var(--mm-primary);
  font-size: 13px;
  font-weight: 600;
}

h1,
h2,
p {
  margin: 0;
}

h1 {
  font-size: 30px;
  font-weight: 650;
  letter-spacing: -0.3px;
}
.panel-head p,
.result-panel p {
  margin-top: 8px;
  color: var(--mm-muted);
  line-height: 1.7;
}

.page-actions {
  display: flex;
  gap: 10px;
}

.task-panel,
.result-panel {
  padding: 24px;
}

.panel-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 18px;
}

.panel-head h2,
.result-panel h2 {
  font-size: 22px;
  font-weight: 600;
}

.task-table {
  overflow: auto;
  border: 1px solid var(--mm-border);
  border-radius: 14px;
}

.task-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  justify-content: flex-start;
  margin-top: 16px;
}

.task-row {
  display: grid;
  grid-template-columns: minmax(180px, .85fr) minmax(160px, .75fr) minmax(150px, .65fr) minmax(170px, .7fr) minmax(260px, 1.25fr) 120px;
  gap: 16px;
  align-items: center;
  min-width: 1120px;
  padding: 16px;
  border-bottom: 1px solid var(--mm-border);
}

.task-row:last-child {
  border-bottom: 0;
}

.task-row.head {
  background: var(--mm-surface);
  color: var(--mm-muted);
  font-size: 13px;
  font-weight: 600;
}

.task-row strong {
  display: block;
  font-weight: 650;
}

.task-row em {
  display: block;
  margin-top: 4px;
  color: var(--mm-muted);
  font-size: 13px;
  font-style: normal;
}

.task-row > input {
  min-height: 42px;
  width: 100%;
  padding: 0 12px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
}

.task-row p {
  color: var(--mm-muted);
  line-height: 1.6;
}

.empty {
  padding: 40px;
  color: var(--mm-muted);
  text-align: center;
}

.result-summary {
  display: grid;
  gap: 8px;
  margin-top: 14px;
  padding: 14px;
  border: 1px solid rgba(18, 184, 134, .22);
  border-radius: 8px;
  background: var(--mm-success-soft);
}

.result-summary.failed {
  border-color: rgba(255, 56, 92, .28);
  background: var(--mm-primary-soft);
}

.summary-line {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
}

.summary-line strong {
  font-weight: 650;
}

.summary-line span {
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(18, 184, 134, .12);
  color: var(--mm-success);
  font-size: 13px;
  font-weight: 650;
}

.result-summary.failed .summary-line span {
  background: rgba(255, 56, 92, .12);
  color: var(--mm-primary);
}

.summary-line em {
  color: var(--mm-muted);
  font-size: 13px;
  font-style: normal;
}

.next-run {
  display: grid;
  gap: 4px;
  color: var(--mm-text);
  font-weight: 600;
}

.next-run em {
  margin-top: 0;
  color: var(--mm-muted);
  font-size: 12px;
  font-weight: 400;
}

.next-run.invalid {
  color: var(--mm-primary);
}

@media (max-width: 760px) {
    .panel-head {
    display: grid;
  }

  .page-actions {
    flex-wrap: wrap;
  }
}
</style>
