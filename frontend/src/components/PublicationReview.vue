<template>
  <section class="history-review">
    <div class="head">
      <h3>历史成品核对 · {{ count }} 条待核对</h3>
      <div class="actions">
        <BaseButton v-if="archives && filter !== 'archived'" type="button" variant="ghost"
          :disabled="!!busy" @click="showArchives">已归档（{{ archives }}）</BaseButton>
        <BaseButton v-if="!running" type="button" :disabled="!!busy" @click="request('preview', {}, filter === 'archived' ? filter : '')">
          {{ busy === 'preview' ? '正在读取…' : error ? '重新连接并预览' : plan ? '重新预览' : '预览核对范围' }}
        </BaseButton>
        <BaseButton v-else type="button" :disabled="!!busy || stopping" @click="request('cancel')">
          {{ stopping ? '正在停止…' : '停止核对' }}
        </BaseButton>
      </div>
    </div>
    <p>只核对原算力端完成的转码记录，不重新下载、转码、入库或更改媒体文件。</p>
    <p v-if="!plan && report.history_review_v2"><span v-if="report.automatic_history_review">接单期间空闲时自动核对。</span>暂停时可以单独核对，不会恢复接单或清理工作副本。</p>
    <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
    <NoticeBanner v-else-if="message">{{ message }}</NoticeBanner>
    <template v-if="plan">
      <p v-if="running" aria-live="polite">
        {{ plan.automatic ? '自动核对中' : '正在核对' }} · 已核对 {{ plan.done }} / {{ plan.total }}
        <span v-if="current"> · {{ current }} {{ Math.floor(plan.progress * 100) }}%</span>
        <br>关闭窗口后核对继续。{{ plan.paused ? '算力端保持暂停。' : '暂停算力会停止本批次。' }}
        <span v-if="plan.extended && report.automatic_history_review">手动停止后，自动核对暂缓 24 小时，仍可手动核对。</span>
      </p>
      <template v-else-if="preview">
        <p v-if="plan.paused">{{ plan.extended
          ? '算力已暂停。可单独核对，不恢复接单、不交接或清理工作副本。'
          : '当前算力端暂停时仅支持预览。恢复接单后请重新预览。' }}</p>
        <p v-else-if="plan.extended && report.automatic_history_review">手动预览期间暂缓自动核对，可直接开始本次核对。</p>
      </template>
      <p v-else aria-live="polite">{{ plan.state === 'done' ? '核对结束' : '核对已停止' }} · 恢复回执 {{ counts.verified }} 条 · 保留待查 {{ count }} 条<span v-if="count">。重新预览后可继续处理。</span></p>
      <p v-if="activeMissing" class="warning">{{ activeMissing }} 条成品缺失，媒体库仍登记为有效版本。归档只关闭提醒，请另行查找或修正版本。</p>
      <div v-if="rows.length" class="tools">
        <div class="actions">
          <select v-model="filter" aria-label="筛选历史成品">
            <option value="">{{ plan.extended ? '未归档' : '全部记录' }}（{{ rows.length - counts.archived }}）</option>
            <option value="ready">可校验（{{ counts.ready }}）</option>
            <option value="missing">原路径待查（{{ counts.missing }}）</option>
            <option value="pending">需另行核对（{{ counts.pending }}）</option>
            <option v-if="!preview" value="verified">回执已恢复（{{ counts.verified }}）</option>
            <option v-if="preview && plan.extended && scope.archivable" value="archivable">可归档（{{ scope.archivable }}）</option>
            <option v-if="plan.extended" value="archived">已归档（{{ counts.archived }}）</option>
          </select>
          <input v-if="plan.extended" v-model="search" type="search" placeholder="查找番号或任务" aria-label="查找历史成品">
        </div>
        <div v-if="preview" class="actions">
          <BaseButton v-if="filter === 'archived'" type="button" :disabled="!!busy || !restore" @click="confirm(restore)">
            撤销归档（{{ selected.length }}）
          </BaseButton>
          <template v-else>
            <BaseButton v-if="plan.extended && (archive || scope.visible.some(row => row.archivable))" type="button"
              :disabled="!!busy || !archive" @click="confirm(archive)">忽略并归档{{ selected.length ? '（' + selected.length + '）' : '' }}</BaseButton>
            <BaseButton v-if="scope.ready.length || !plan.extended" type="button" variant="primary"
              :disabled="!!busy || !start" @click="confirm(start)">
              {{ plan.paused && plan.extended ? '单独核对' : '开始批量核对' }}（{{ scope.ready.length }}）
            </BaseButton>
          </template>
        </div>
      </div>
      <p v-if="!plan.extended && preview && filter">筛选只改变显示范围，批量核对包括全部可校验项。</p>
      <p v-if="filter === 'archived'">已归档的记录不再计入待核对。撤销后可重新核对，媒体文件不变。</p>
      <div v-if="preview && plan.extended && scope.selectable.length" class="selection">
        <label><input type="checkbox" :checked="all" :indeterminate="!!selected.length && !all"
          :disabled="!!busy" @change="selectAll">全选当前可选 {{ scope.selectable.length }} 条</label>
        <span v-if="selected.length">已选 {{ selected.length }} 条</span>
        <span v-if="selected.length && filter !== 'archived' && !archive">选中项中有不可归档记录<span v-if="scope.archivable">，可筛选“可归档”后全选</span></span>
      </div>
      <p v-if="preview && scope.ready.length">
        {{ selected.length ? '选中项中' : plan.extended && (filter || search) ? '当前筛选中' : '共' }}可校验 {{ scope.ready.length }} 条（{{ scope.size }}）
        <span v-if="!filter && !search && !selected.length"> · 原路径待查 {{ counts.missing }} 条 · 需另行核对 {{ counts.pending }} 条</span>
      </p>
      <div v-if="rows.length" :key="filter" class="records" tabindex="0" aria-label="历史成品明细">
        <div v-for="item in scope.visible" :key="item.job_id" class="record">
          <input v-if="preview && plan.extended" v-model="selected" :value="item.job_id" type="checkbox"
            :disabled="!!busy || !scope.selectable.includes(item)" :aria-label="'选择 ' + name(item)">
          <details>
            <summary>
              <strong>{{ name(item) }}</strong> · {{ links[item.link] }} · {{ label(item) }}
              <span v-if="item.previous_mismatch && item.result === 'ready'" class="warning"> · 上次内容不符</span>
              <span v-if="item.active_missing" class="warning"> · 有效版本缺失</span>
            </summary>
            <p v-if="archived(item)">归档原因 · {{ reasons[item.archive_reason] || '历史归档' }}
              <span v-if="item.archived_at"> · {{ new Date(item.archived_at * 1000).toLocaleString() }}</span>
            </p>
            <p>原路径 · {{ item.output_path }}</p>
            <p>转码记录 · {{ item.job_id }}</p>
            <p v-for="hint in item.hints" :key="hint">{{ hint }}</p>
            <p v-if="item.result === 'missing'">请核查共享映射、历史版本、移动记录和回收站。索引只提供线索，系统不会改绑路径。</p>
            <p v-if="item.result === 'offline'">共享目录暂时无法访问，请等待恢复后重新预览。</p>
          </details>
        </div>
        <p v-if="!scope.visible.length">当前筛选没有匹配记录。</p>
      </div>
      <p v-else>当前没有需要核对的记录。</p>
    </template>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { postJson } from '../lib/api'
import { reviewDecision, reviewGroup, reviewScope } from '../lib/publicationReview.mjs'

const props = defineProps({ report: { type: Object, required: true } })
const plan = ref(null)
const busy = ref('')
const stopping = ref(false)
const error = ref('')
const message = ref('')
const filter = ref('')
const search = ref('')
const selected = ref([])
let timer, closed = false
const links = {
  linked: '任务和版本齐全', task: '仅任务', version: '仅版本', independent: '独立回执',
  conflict: '关联有冲突', active_task: '任务需单独处理'
}
const reasons = { manual: '手动忽略', superseded: '已被新版本替换', trashed: '已移至回收站' }
const labels = {
  ready: '可校验', excluded: '已跳过', verified: '回执已恢复', changed: '文件属性变化',
  mapping: '请核对允许目录', offline: '共享目录不可用', missing: '原路径待查',
  conflict: '身份待核对', mismatch: '内容摘要不一致', busy: '正在验收，稍后重试',
  retry: '校验未完成，请重试', stopped: '已停止'
}
const rows = computed(() => plan.value?.rows || [])
const running = computed(() => plan.value?.state === 'running')
const preview = computed(() => plan.value?.state === 'preview')
const current = computed(() => rows.value.find(r => r.job_id === plan.value.current)?.av_id || '')
const scope = computed(() => reviewScope(plan.value, filter.value, search.value, selected.value))
const counts = computed(() => scope.value.counts)
const count = computed(() => plan.value ? scope.value.outstanding : props.report.publication_pending || 0)
const archives = computed(() => plan.value ? counts.value.archived : props.report.publication_archived || 0)
const activeMissing = computed(() => scope.value.visible.filter(r => r.active_missing).length)
const all = computed(() => selected.value.length === scope.value.selectable.length)
const start = computed(() => reviewDecision(plan.value, 'start', scope.value))
const archive = computed(() => reviewDecision(plan.value, 'archive', scope.value))
const restore = computed(() => reviewDecision(plan.value, 'restore', scope.value))

watch([filter, search], () => { selected.value = [] }, { flush: 'sync' })
function name(row) { return row.av_id || row.task_id || row.job_id }
function archived(row) { return reviewGroup(row) === 'archived' }
function label(row) {
  if (archived(row)) return '已归档'
  if (running.value && row.job_id === plan.value.current) return '正在核对'
  if (row.result === 'ready' && !row.eligible) return '已跳过'
  if (row.result === 'ready' && plan.value.state === 'stopped') return '尚未核对'
  return labels[row.result] || '等待核对'
}
function selectAll(event) {
  selected.value = event.target.checked ? scope.value.selectable.map(item => item.job_id) : []
}
function showArchives() {
  if (!preview.value && !running.value) return request('preview', {}, 'archived')
  filter.value = 'archived'
  search.value = ''
}
function confirm(decision) {
  if (decision && window.confirm(decision.message)) request(decision.body.action, decision.body)
}

async function request(action, body = {}, nextFilter = '') {
  if (busy.value || closed) return
  clearTimeout(timer)
  busy.value = action
  error.value = message.value = ''
  const missing = action === 'archive' && scope.value.checked.some(row => row.active_missing)
  try {
    const result = await postJson('/api/postprocess/storage/history', {
      action, worker_id: props.report.worker_id, token: plan.value?.token, ...body
    })
    if (closed) return
    if (['preview', 'archive', 'restore'].includes(action)) {
      stopping.value = false
      plan.value = result
      if (action === 'archive') {
        message.value = `已归档 ${body.ids.length} 条。可在“已归档”中撤销。`
        if (missing) message.value += '归档未修复缺失的有效版本，请在媒体库核查。'
      }
      if (action === 'restore') message.value = `已撤销 ${body.ids.length} 条归档，核对范围已更新。`
    } else {
      if (result.token !== plan.value.token) throw new Error('核对范围已变化，请重新预览')
      const previous = new Map(rows.value.map(r => [r.job_id, r]))
      result.rows = result.rows.map(r => ({ ...previous.get(r.job_id), ...r }))
      if (action === 'cancel') stopping.value = true
      plan.value = { ...plan.value, ...result }
    }
    if (!['status', 'cancel'].includes(action)) {
      filter.value = plan.value.extended ? nextFilter : ''
      search.value = ''
      selected.value = []
    }
    if (running.value) timer = setTimeout(() => request('status'), 1800)
  } catch (err) {
    error.value = err.message
    plan.value = null
    filter.value = search.value = ''
    selected.value = []
  } finally {
    busy.value = ''
  }
}
onBeforeUnmount(() => { closed = true; clearTimeout(timer) })
</script>

<style scoped>
.history-review { min-width: 0; padding: 16px; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); }
.head, .tools, .actions, .selection, .selection label { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.head, .tools { justify-content: space-between; }
h3 { margin: 0; font-weight: 650; }
p, details, .selection { font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
p, .selection { margin: 6px 0; color: var(--mm-muted); }
.warning { color: var(--mm-danger); }
.tools { margin: 12px 0 8px; }
select, input[type="search"] { background: var(--mm-control-bg); color: var(--mm-text); border: 1px solid var(--mm-border);
  border-radius: var(--mm-radius-sm); padding: 0 8px; min-height: var(--mm-button-height-md); font-size: 13px; max-width: 100%; }
input[type="search"] { width: 155px; }
input[type="checkbox"] { width: 16px; height: 16px; flex: none; cursor: pointer; }
input:disabled { cursor: not-allowed; }
.records { max-height: min(300px, 36vh); overflow: auto; margin-top: 8px; }
.record { display: flex; align-items: flex-start; gap: 10px; padding: 8px 0; border-top: 1px solid var(--mm-border); }
.record > input { margin-top: 3px; }
details { min-width: 0; flex: 1; }
summary, label { cursor: pointer; }
</style>
