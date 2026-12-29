<template>
  <section class="history-review">
    <div class="head">
      <h3>历史成品核对 · {{ count }} 条待核对</h3>
      <BaseButton v-if="!running" type="button" :disabled="busy" @click="request('preview')">
        {{ busy ? '正在核对…' : plan ? '重新预览' : '预览核对范围' }}
      </BaseButton>
      <BaseButton v-else type="button" :disabled="busy || stopping" @click="request('cancel')">
        {{ stopping ? '正在停止…' : '停止核对' }}
      </BaseButton>
    </div>
    <p>仅核对原算力端曾经完成的转码回执。不会重新转码、下载、入库或更改媒体文件。</p>
    <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
    <template v-if="plan">
      <p v-if="running" aria-live="polite">
        已核对 {{ plan.done }} / {{ plan.total }} · {{ current }} {{ Math.floor(plan.progress * 100) }}%
        <br>关闭窗口后核对继续，暂停算力会停止本批次。
      </p>
      <p v-else-if="plan.state === 'preview'">
        可校验 {{ eligible.length }} 条（{{ size }}） · 原路径待查 {{ missing }} 条 · 需另行核对 {{ rows.length - missing - eligible.length }} 条
      </p>
      <p v-else aria-live="polite">{{ plan.state === 'done' ? '核对结束' : '核对已停止' }} · 恢复回执 {{ verified }} 条 · 保留待查 {{ rows.length - verified }} 条</p>
      <p v-if="plan.paused">算力已暂停。恢复接单后请重新预览。</p>
      <div v-if="rows.length" class="actions">
        <BaseButton v-if="plan.state === 'preview'" type="button" variant="primary"
          :disabled="busy || !eligible.length || plan.paused" @click="start">开始批量核对（{{ eligible.length }}）</BaseButton>
        <select v-model="filter" aria-label="筛选历史成品">
          <option value="">全部记录</option>
          <option value="pending">需另行核对</option>
          <option value="missing">原路径待查</option>
          <option value="verified">回执已恢复</option>
        </select>
      </div>
      <p v-if="filter && plan.state === 'preview'">筛选只改变显示范围，批量核对包括全部可校验项。</p>
      <div class="records">
        <details v-for="item in visible" :key="item.job_id">
          <summary>{{ item.av_id || item.task_id }} · {{ links[item.link] }} · {{ label(item) }}</summary>
          <p>原路径 · {{ item.output_path }}</p>
          <p>转码记录 · {{ item.job_id }}</p>
          <p v-for="hint in item.hints" :key="hint">{{ hint }}</p>
          <p v-if="item.result === 'missing'">请核查共享映射、历史版本、移动记录和回收站。索引只提供线索，系统不会改绑路径。</p>
        </details>
        <p v-if="filter && !visible.length">此分类没有记录</p>
      </div>
    </template>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { postJson } from '../lib/api'

const props = defineProps({ report: { type: Object, required: true } })
const plan = ref(null)
const busy = ref(false)
const stopping = ref(false)
const error = ref('')
const filter = ref('')
let timer, closed = false
const links = {
  linked: '任务和版本齐全', task: '仅任务', version: '仅版本', independent: '独立回执',
  conflict: '关联有冲突', active_task: '任务需单独处理'
}
const labels = {
  ready: '可校验', excluded: '已跳过', verified: '回执已恢复', changed: '文件属性变化',
  mapping: '请核对允许目录', offline: '共享目录不可用', missing: '原路径待查',
  conflict: '身份待核对', mismatch: '内容摘要不一致', busy: '正在验收，稍后重试',
  retry: '校验未完成，请重试', stopped: '已停止'
}
const rows = computed(() => plan.value?.rows || [])
const running = computed(() => plan.value?.state === 'running')
const current = computed(() => rows.value.find(r => r.job_id === plan.value.current)?.av_id || '')
const eligible = computed(() => rows.value.filter(r => r.eligible))
const missing = computed(() => rows.value.filter(r => r.result === 'missing').length)
const verified = computed(() => rows.value.filter(r => r.result === 'verified').length)
const count = computed(() => plan.value ? rows.value.length - verified.value : props.report.publication_pending || 0)
const size = computed(() => (eligible.value.reduce((sum, r) => sum + r.size, 0) / 1073741824).toFixed(2) + ' GiB')
const visible = computed(() => rows.value.filter(r => {
  if (filter.value === 'pending') return !['missing', 'verified'].includes(r.result) &&
    (r.result !== 'ready' || !r.eligible || plan.value.state === 'stopped')
  return !filter.value || r.result === filter.value
}))
function label(row) {
  if (running.value && row.job_id === plan.value.current) return '正在核对'
  if (row.result === 'ready' && !row.eligible) return '已跳过'
  if (row.result === 'ready' && plan.value.state === 'stopped') return '尚未核对'
  return labels[row.result] || '等待核对'
}
function start() {
  if (window.confirm(`逐个读取全部 ${eligible.value.length} 份可校验成品（约 ${size.value}），计算 SHA-256。仅在内容一致且身份明确时更新回执，保留原始记录。确认开始？`)) {
    request('start')
  }
}
async function request(action) {
  if (busy.value || closed) return
  clearTimeout(timer)
  busy.value = true
  error.value = ''
  try {
    const result = await postJson('/api/postprocess/storage/history', {
      action, worker_id: props.report.worker_id, token: plan.value?.token,
      ...(action === 'start' ? { confirmed: true, approval: plan.value.approval } : {})
    })
    if (closed) return
    if (action === 'preview') {
      filter.value = ''
      stopping.value = false
    } else {
      if (result.token !== plan.value.token) throw new Error('核对范围已变化，请重新预览')
      const previous = new Map(rows.value.map(r => [r.job_id, r]))
      result.rows = result.rows.map(r => ({ ...previous.get(r.job_id), ...r }))
      if (action === 'cancel') stopping.value = true
    }
    plan.value = result
    if (running.value) timer = setTimeout(() => request('status'), 1800)
  } catch (err) {
    error.value = err.message
    if (running.value) plan.value = null
  } finally {
    busy.value = false
  }
}
onBeforeUnmount(() => { closed = true; clearTimeout(timer) })
</script>

<style scoped>
.history-review { min-width: 0; padding: 16px; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); }
.head, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; justify-content: space-between; }
h3 { margin: 0; font-weight: 650; }
p, details { font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
p { margin: 6px 0; color: var(--mm-muted); }
.records { max-height: min(300px, 36vh); overflow: auto; margin-top: 8px; }
details { border-top: 1px solid var(--mm-border); padding: 7px 0; }
summary { cursor: pointer; }
</style>
