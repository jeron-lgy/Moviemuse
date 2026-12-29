<template>
  <Teleport to="body">
    <dialog ref="dialog" class="maintenance-dialog" aria-labelledby="maintenance-title"
      @cancel.prevent="cancel" @click.self="close">
      <div class="surface" :class="{ expanded: plan }">
        <header>
          <h2 id="maintenance-title"><component :is="copies ? HardDrive : ListChecks" :size="22" aria-hidden="true" />{{ copies ? '工作副本与回执' : '播放关联核对' }}</h2>
          <div v-if="plan" class="row tools">
            <BaseButton type="button" :variant="expired ? 'primary' : 'default'" :disabled="busy" @click="copies ? preview() : previewHistory()">
              <RefreshCw :size="15" aria-hidden="true" />重新试算
            </BaseButton>
          </div>
          <button class="close" type="button" aria-label="关闭核对窗口" autofocus @click="close"><X :size="21" /></button>
        </header>
        <div class="maintenance" :class="{ grouped: plan && group === 'history' }">
          <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
          <p v-if="!state && !error" role="status">正在读取核对记录…</p>
          <div v-if="plan && copies" class="policy row">
            <label>入库后保留
              <select v-model="hours" :disabled="busy" aria-label="工作副本保留时间">
                <option v-for="[value, name] in choices" :key="value" :value="value">{{ name }}</option>
              </select>
            </label>
            <BaseSwitch v-model="automatic" label="自动处理今后入库的副本" :disabled="busy" />
            <BaseSwitch v-if="candidates.length" v-model="includeExisting" :disabled="busy || expired"
              :label="'另将本次未到期的 ' + candidates.length + ' 份纳入策略'" />
            <BaseButton type="button" :disabled="!plan || busy || !changed || expired" @click="changePolicy">确认策略</BaseButton>
            <small>{{ policyText }}。{{ changed ? '确认策略前请查看试算范围。' : '历史副本需另外勾选，未选中的文件保持原状。' }}</small>
          </div>
          <div v-if="running" role="status" class="row">
            <progress :value="state.finished" :max="state.total || 1" />
            {{ state.operation === 'preview' ? '正在核对' : '正在处理' }} {{ state.finished }} / {{ state.total || '…' }}
            <span v-if="state.stage">{{ state.current || '' }} · {{ state.stage }}</span>
            <small>关闭窗口后，已提交的任务仍会继续。</small>
          </div>
          <details v-else-if="state?.results?.length" class="results" :open="state.results.some(r => !r.ok)">
            <summary>{{ state.message }} · 查看结果</summary>
            <div v-for="result in state.results" :key="result.id" :class="{ failed: !result.ok }">{{ result.id }} · {{ result.message }}</div>
          </details>
          <p v-else-if="!plan && state?.message" role="status">{{ state.message }}</p>
          <template v-if="plan">
            <div v-if="copies" class="facts">
              <div><small>工作副本 · {{ stats.copies }} 份</small><strong>{{ bytes(stats.bytes) }}</strong></div>
              <div><small>回执待核对 · {{ stats.recheck }} 份</small><strong>{{ bytes(stats.recheck_bytes) }}</strong></div>
              <div><small>本次可清理 · {{ stats.copy_actions.cleanup || 0 }} 份</small><strong>{{ bytes(stats.due_bytes) }}</strong></div>
              <div><small>交接回执</small><strong>{{ stats.copy_actions.archive || 0 }} 份</strong></div>
            </div>
            <p v-if="group === 'copies'">不清理做种源、播放库、{{ stats.captions }} 份字幕和 {{ stats.parts }} 份 .part 残留（{{ bytes(stats.part_bytes) }}）。仅交接回执不会删除文件。</p>
            <p v-if="copies && stats.copy_actions.paused">算力端已暂停，保留 {{ stats.copy_actions.paused }} 份工作副本，其中 {{ stats.paused_due }} 份已到期。恢复后请重新试算。</p>
            <p v-if="copies && stats.backlog">
              {{ stats.backlog }} 份到期副本需单独确认，恢复算力不会自动清理。
              <BaseButton type="button" variant="ghost" @click="search = ''; filter = 'backlog'">查看待确认</BaseButton>
            </p>
            <div class="row tabs">
              <BaseButton v-for="tab in tabs" :key="tab.id" type="button" :aria-pressed="group === tab.id"
                variant="ghost" @click="choose(tab.id)">
                {{ tab.name }} <span>{{ tab.count }}</span>
              </BaseButton>
              <BaseButton v-if="group !== 'copies' && auditRows.length" type="button" :disabled="locked" @click="saveAudit">
                保存核对结果（{{ auditRows.length }}）
              </BaseButton>
              <small v-if="group === 'history'" :class="{ failed: expired }">
                {{ expired ? '试算已过期，请重新试算' : '有效至 ' + date(plan.expires) }}
              </small>
              <input v-if="group !== 'history'" v-model.trim="search" type="search" aria-label="查找试算番号" placeholder="查找番号">
              <select v-if="group !== 'history'" v-model="filter" aria-label="筛选试算结果">
                <option value="">全部结果</option>
                <option v-if="group === 'copies'" value="recheck">待核对回执</option>
                <option v-if="copies && stats.backlog" value="backlog">恢复后待确认</option>
                <option v-for="key in filterKeys" :key="key" :value="key">{{ labels[key] }}</option>
              </select>
            </div>
            <p v-if="group === 'history' && auditRows.length">已核实 {{ verifiedCount }} 部 · 需复核 {{ auditRows.length - verifiedCount }} 部。保存后保留原关联、做种和媒体文件，不启动任务。</p>
            <HistoryReview v-if="tabs.some(t => t.id === 'history' && t.count)" v-show="group === 'history'" ref="editor" :key="plan.token" :plan="plan" :locked="locked" :expired="expired"
              :initial-search="historySearch" :initial-tier="historyTier" @confirm="confirmHistory" />
            <div v-if="group !== 'history'" class="review-list" tabindex="0" aria-label="试算明细">
              <table>
                <thead><tr>
                  <th><input :checked="all" type="checkbox" aria-label="选择当前筛选中可执行的项目"
                    :disabled="locked || !selectable.length" @change="selectAll"></th>
                  <th>番号</th><th>试算建议</th>
                  <th>{{ group === 'copies' ? '大小与到期时间' : '范围与依据' }}</th><th>说明</th>
                </tr></thead>
                <tbody>
                  <tr v-for="entry in visible" :key="entry.run || entry.id">
                    <td><input v-if="actionable.includes(entry.action)" v-model="selected" type="checkbox" :disabled="locked"
                      :value="entry.run || entry.id" :aria-label="'选择 ' + entry.id"></td>
                    <td><BaseButton v-if="entry.tier" size="sm" type="button" @click="showHistory(entry.id)">
                      {{ entry.tier }} · {{ entry.id }}
                    </BaseButton><strong v-else>{{ entry.id }}</strong></td>
                    <td><StatusPill :tone="tone(entry.action)">{{ labels[entry.action] }}</StatusPill></td>
                    <td v-if="group === 'copies'">{{ bytes(entry.bytes) }} · {{ entry.expires ? date(entry.expires) :
                      entry.expires === null ? '永久保留' : '—' }}</td>
                    <td v-else>{{ evidence(entry) }}</td>
                    <td>{{ entry.reason }}{{ entry.verified ? ' · SHA-256 已核验' : '' }}{{ entry.automatic ? ' · 已纳入自动处理' : '' }}</td>
                  </tr>
                  <tr v-if="!visible.length"><td colspan="5">没有匹配的项目</td></tr>
                </tbody>
              </table>
            </div>
            <footer v-if="group !== 'history'" class="row">
              <small>{{ expired ? '试算已失效，请重新试算' : '试算有效至 ' + date(plan.expires) }} · 已选 {{ selected.length }} 项</small>
              <BaseButton v-for="action in availableActions" :key="action" type="button"
                :variant="action === 'cleanup' ? 'danger' : 'default'" :disabled="locked || !selection(action).length"
                @click="commit(action)">{{ buttonNames[action] }}（{{ selection(action).length }}）</BaseButton>
            </footer>
          </template>
          <div v-else-if="!running && state" class="start">
            <button v-if="!copies" type="button" :disabled="busy" @click="previewHistory">
              <ListChecks :size="24" /><strong>历史入库核对</strong>
              <span>核对 Jellyfin 与 qB 记录，批量选择每部影片的播放版本。</span>
            </button>
            <button v-else type="button" :disabled="busy" @click="preview">
              <HardDrive :size="24" /><strong>试算工作副本与回执</strong>
              <span>同时核对工作副本和算力端回执，查看可清理空间与保留策略。</span>
            </button>
            <small>试算不修改订阅和媒体。核对结果有效期为 30 分钟。</small>
          </div>
        </div>
      </div>
    </dialog>
  </Teleport>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { X, ListChecks, HardDrive, RefreshCw } from '@lucide/vue'
import { api, postJson } from '../lib/api'
import HistoryReview from './HistoryReview.vue'
import { BaseButton, BaseSwitch, NoticeBanner, StatusPill } from './ui'

const props = defineProps({ copies: Boolean, initialSearch: { type: String, default: '' }, initialTier: { type: String, default: '' } })
const emit = defineEmits(['close', 'refresh'])
const dialog = ref(null)
const editor = ref(null)
function discard() {
  return !editor.value?.hasDraft || window.confirm('已勾选的影片还没有提交，确定放弃这些选择？')
}
function close() {
  if (discard()) emit('close')
}
function cancel() {
  if (group.value === 'history' && editor.value?.backToChoices()) return
  close()
}
const endpoint = '/api/subscriptions/standard/maintenance'
const choices = [[24, '24 小时'], [168, '7 天'], [0, '确认后立即清理'], [-1, '永久保留']]
const labels = { archive: '可交接', cleanup: '已到期', paused: '暂停保留', released: '已清理', retain: '保留中', superseded: '历史版本', review: '人工核对',
  managed: '标准库', repair: '可修复', keep: '保留', waiting: '等待资源', align: '仅校正状态',
  rebind: '同路径换 ID', relocate: '跨目录关联', choose: '手动选择' }
const buttonNames = { archive: '交接回执', cleanup: '清理到期副本', repair: '修复订阅记录' }
const actionable = Object.keys(buttonNames)
const state = ref(null)
const error = ref('')
const group = ref(props.copies ? 'copies' : 'history')
const historySearch = ref(props.initialSearch)
const historyTier = ref(props.initialTier)
const search = ref(props.initialSearch)
const filter = ref('')
const selected = ref([])
const hours = ref(24)
const automatic = ref(false)
const includeExisting = ref(false)
const sending = ref(false)
const expired = ref(false)
const running = computed(() => state.value?.state === 'running')
const busy = computed(() => sending.value || running.value)
// The controller shares one preview. History-only results contain no copy plan.
const plan = computed(() => props.copies && state.value?.preview?.history_only ? null : state.value?.preview)
const stats = computed(() => plan.value?.summary)
const auditRows = computed(() => (plan.value?.subscriptions || []).filter(r => r.audit_code))
const verifiedCount = computed(() => auditRows.value.filter(r => r.audit_code === 'ok').length)
function saveAudit() {
  if (!locked.value && window.confirm(`重新核对并记录 ${auditRows.value.length} 部历史订阅？只保存检查结果，不更改播放版本、文件和排队任务。`)) {
    return request('/confirm', { action: 'record', token: plan.value.token, confirmed: true, ids: auditRows.value.map(r => r.id) })
  }
}
const candidates = computed(() => automatic.value && [24, 168].includes(hours.value) && state.value?.policy?.hours === hours.value
  ? (plan.value?.copies || []).filter(c => !c.automatic && ['archive', 'retain'].includes(c.action)
    && c.expires > Date.now() / 1000) : [])
const changed = computed(() => props.copies && (state.value?.policy?.hours !== hours.value ||
  state.value?.policy?.automatic !== automatic.value || (includeExisting.value && candidates.value.length > 0)))
const locked = computed(() => busy.value || expired.value || changed.value)
const policyText = computed(() => {
  const policy = state.value.policy
  if (!policy.automatic) return '自动清理未开启'
  return '已开启自动处理，起点为 ' + date(policy.since)
})
const tabs = computed(() => props.copies ? [] : [
  { id: 'history', name: '待核对', count: Object.values(stats.value.tiers || {}).reduce((a, b) => a + b, 0) },
  { id: 'subscriptions', name: '全部订阅', count: stats.value.subscriptions }])
const availableActions = computed(() => group.value === 'copies' ? ['archive', 'cleanup'] : ['repair'])
const filterKeys = computed(() => Object.keys(group.value === 'copies' ? stats.value.copy_actions : stats.value.history))
const visible = computed(() => (plan.value?.[group.value] || []).filter(entry =>
  (!search.value || entry.id.toLowerCase().includes(search.value.toLowerCase())) &&
  (!filter.value || (['recheck', 'backlog'].includes(filter.value) ? entry[filter.value] : entry.action === filter.value))))
const selectable = computed(() => visible.value.filter(entry => actionable.includes(entry.action)))
const all = computed(() => Boolean(selectable.value.length) && selected.value.length === selectable.value.length)
function selectAll() {
  selected.value = all.value ? [] : selectable.value.map(entry => entry.run || entry.id)
}
function selection(action) {
  return selectable.value.filter(e => (e.action === action || (action === 'archive' && e.can_archive))
    && selected.value.includes(e.run || e.id))
}
function choose(id) {
  group.value = id
  filter.value = ''
  if (id === 'history') historySearch.value = ''
}
function showHistory(id) {
  choose('history')
  historySearch.value = id
}
function tone(action) { return ['review', 'cleanup'].includes(action) ? 'danger' : actionable.includes(action) ? 'primary' : 'neutral' }
function evidence(entry) {
  if (entry.scope === 'standard') return '标准库'
  if (entry.manual) return '历史 · 已手选'
  const qb = { unbound: '未绑定', bound: '原任务', receipt: '成功回执', missing: '未找到',
    incomplete: '不完整', conflict: '冲突', separate: '独立目录' }
  return '历史 · qB ' + (qb[entry.qb] || '—') + ' · Jellyfin ' + entry.matches + ' 项'
}
function date(t) {
  return new Date(t * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}
function bytes(value) {
  return !value ? '0 B' : value >= 1e9 ? (value / 1e9).toFixed(2) + ' GB' : (value / 1e6).toFixed(2) + ' MB'
}
let timer, expiryTimer, stopped = false, initialized = false
async function refresh() {
  clearTimeout(timer)
  try {
    const data = await api(endpoint)
    if (stopped) return
    const done = running.value && data.state !== 'running'
    state.value = data
    if (plan.value && group.value === 'history' && !tabs.value.find(t => t.id === 'history')?.count) choose('subscriptions')
    error.value = ''
    if ((!data.preview && !running.value) || data.preview?.history_only || !initialized) {
      hours.value = data.policy.hours
      automatic.value = data.policy.automatic
      initialized = true
    }
    expired.value = false
    clearTimeout(expiryTimer)
    if (plan.value) expiryTimer = setTimeout(() => { expired.value = true }, Math.max(0, data.preview.expires * 1000 - Date.now()))
    if (running.value) timer = setTimeout(refresh, 1800)
    else if (done || data.preview) emit('refresh')
  } catch (err) {
    error.value = err.message
    if (running.value && !stopped) timer = setTimeout(refresh, 5000)
  }
}
async function request(path, payload = {}, nextGroup = '') {
  if (busy.value) return
  if (payload.action !== 'choose' && !discard()) return
  sending.value = true
  selected.value = []
  try {
    state.value = await postJson(endpoint + path, payload)
    if (nextGroup === 'history') showHistory(props.initialSearch)
    else if (nextGroup) choose(nextGroup)
    await refresh()
    if (!running.value) emit('refresh')
  } catch (err) {
    error.value = err.message
    expired.value = true
  } finally { sending.value = false }
}
function preview() { return request('/preview', {}, 'copies') }
function previewHistory() {
  return request('/preview-history', {}, 'history')
}
function confirmHistory(payload) {
  if (locked.value || payload.token !== plan.value?.token) return
  if (payload.action === 'choose') {
    historyTier.value = 'E'
    historySearch.value = ''
  }
  return request('/confirm', payload)
}
function commit(action) {
  const rows = selection(action)
  if (!rows.length || locked.value) return
  const description = {
    archive: '只登记算力端与控制端交接，不删除文件。',
    cleanup: '永久删除所选的独立工作视频，共 ' + bytes(rows.reduce((n, row) => n + row.bytes, 0)) + '。保留做种源、播放版、字幕和中断文件。',
    repair: '仅更新开发副本的订阅状态和已核实的 Jellyfin 条目，不接管下载、不修改媒体。'
  }
  if (!window.confirm(buttonNames[action] + '，共 ' + rows.length + ' 项。' + description[action] + '\n' +
      rows.map(e => e.id).join('、') + '\n确认继续？')) return
  return request('/confirm', { action, confirmed: true, token: plan.value.token, ids: rows.map(e => e.run || e.id) })
}
function changePolicy() {
  if (!plan.value || expired.value || busy.value || !changed.value) return
  const summary = choices.find(([v]) => v === hours.value)[1]
  const notice = automatic.value ? '自动交接今后入库的副本，' + (hours.value < 0 ? '永不清理' :
    hours.value === 0 ? '入库后立即永久删除工作视频' : '入库满 ' + summary + ' 后自动永久删除工作视频') : '关闭自动处理'
  const included = includeExisting.value ? candidates.value : []
  const existing = included.length ? '另授权交接以下 ' + included.length + ' 份独立工作视频，按各自原入库时间到期后永久删除，共 ' +
    bytes(included.reduce((n, row) => n + row.bytes, 0)) + '。\n' + included.map(c => c.id).join('、') :
    '本次不会新增任何历史副本。'
  if (!window.confirm(notice + '。' + existing + '\n做种源、播放版与字幕保持原状。确认保存策略？')) return
  return request('/confirm', { action: 'policy', confirmed: true, token: plan.value.token,
    hours: hours.value, automatic: automatic.value, include: included.map(c => c.run) })
}
watch([automatic, hours, () => plan.value?.token], () => { includeExisting.value = false })
watch([group, filter, search, changed], () => { selected.value = [] })
watch([() => props.initialSearch, () => props.initialTier], ([value, key]) => {
  search.value = value
  historyTier.value = key
  showHistory(value)
})
onMounted(() => {
  dialog.value.showModal()
  refresh()
})
onBeforeUnmount(() => {
  stopped = true
  clearTimeout(timer)
  clearTimeout(expiryTimer)
  dialog.value?.close()
})
</script>

<style scoped>
:global(html:has(.maintenance-dialog[open])) { overflow: hidden; }
.maintenance-dialog {
  padding: 0; margin: auto; inset: 0; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-lg);
  width: min(1320px, 94vw); max-width: none; max-height: 94dvh; background: var(--mm-card-bg);
  color: var(--mm-text); overflow: hidden; box-shadow: var(--mm-menu-shadow);
}
.maintenance-dialog:not(:has(.expanded)) { width: min(760px, 94vw); }
.maintenance-dialog::backdrop { background: var(--mm-overlay-bg); backdrop-filter: blur(4px); }
.surface { display: flex; flex-direction: column; max-height: 93dvh; }
.surface.expanded { height: min(92dvh, 980px); }
.maintenance { display: flex; flex-direction: column; gap: 14px; min-width: 0; flex: 1; padding: 20px 24px;
  overflow: auto; overscroll-behavior: contain; }
.maintenance.grouped { padding-top: 12px; }
.maintenance > :not(.history, .review-list) { flex-shrink: 0; }
.maintenance > * { min-width: 0; }
header, .row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
header { flex: none; border-bottom: 1px solid var(--mm-border); padding: 16px 24px; gap: 16px; }
.close { background: transparent; border: 0; cursor: pointer; color: var(--mm-muted); display: grid;
  width: 34px; height: 34px; place-items: center; border-radius: 50%; }
.close:hover { background: var(--mm-surface); color: var(--mm-text); }
.tools :deep(svg) { margin-right: 7px; }
h2, p { margin: 0; }
h2 { display: flex; align-items: center; gap: 10px; font-size: 20px; font-weight: 650; margin-right: auto; }
h2 svg, .start svg { color: var(--mm-primary); }
.start { display: grid; gap: 14px; }
.start button { text-align: left; padding: 20px; display: grid; gap: 10px; align-content: start;
  background: var(--mm-control-bg); border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md);
  cursor: pointer; color: var(--mm-text); }
.start button:hover { background: var(--mm-primary-soft); border-color: var(--mm-primary); }
.start strong { font-size: 16px; }
.start span { color: var(--mm-muted); line-height: 1.65; }
.start small { grid-column: 1 / -1; }
.results { max-height: 112px; overflow: auto; font-size: 13px; color: var(--mm-muted); }
.results summary { cursor: pointer; }
.failed { color: var(--mm-danger); }
.tabs { gap: 6px; border-bottom: 1px solid var(--mm-border); }
.tabs :deep(button) { border-radius: 0; font-weight: 550; padding: 0 10px 9px; gap: 8px; color: var(--mm-muted); }
.tabs :deep(button[aria-pressed=true]) { border-bottom: 2px solid var(--mm-primary); color: var(--mm-text); }
.tabs span { font-size: 12px; background: var(--mm-surface); border-radius: var(--mm-radius-sm); padding: 2px 7px; }
.tabs small { margin: 0 0 8px auto; }
.tabs input { margin-left: auto; }
.tabs input, .tabs select { margin-bottom: 8px; }
p, small { color: var(--mm-muted); line-height: 1.6; font-size: var(--mm-font-size-sm); }
.policy { padding-block: 12px; border-block: 1px solid var(--mm-border); }
select, input[type=search] { background: var(--mm-control-bg); border-radius: var(--mm-radius-sm); border: 1px solid var(--mm-border);
  color: var(--mm-text); min-height: 36px; padding: 0 10px; max-width: 100%; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(180px, 100%), 1fr)); gap: 10px; }
.facts div { display: grid; gap: 4px; background: var(--mm-surface); padding: 12px; border-radius: var(--mm-radius-sm); }
.facts strong { font-size: 20px; font-variant-numeric: tabular-nums; }
.review-list { flex: 1; min-height: 180px; overflow: auto; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-sm); }
table { width: 100%; border-collapse: collapse; font-size: 13px; white-space: nowrap; }
th { position: sticky; top: 0; background: var(--mm-surface); color: var(--mm-muted); z-index: 1; }
td, th { text-align: left; padding: 9px; border-bottom: 1px solid var(--mm-border); }
input[type=checkbox], progress { accent-color: var(--mm-primary); }
footer small { margin-right: auto; }
@media (max-width: 760px) {
  .maintenance-dialog, .maintenance-dialog:not(:has(.expanded)) { width: 100vw; max-height: 100dvh; border-radius: 0; border: 0; }
  .surface, .surface.expanded { max-height: 100dvh; height: 100dvh; }
  header { padding: 10px 14px; gap: 8px; }
  h2 { font-size: 18px; }
  .tools { order: 3; flex-basis: 100%; }
  .tools :deep(button) { flex: 1; font-size: 13px; padding: 0 6px; }
  .maintenance { padding: 12px 14px max(10px, env(safe-area-inset-bottom)); gap: 10px; }
  .maintenance.grouped { padding-bottom: 0; }
  .start { grid-template-columns: minmax(0,1fr); }
  .tabs :deep(button) { padding: 0 4px 6px; gap: 4px; font-size: 13px; }
  .tabs input { margin-left: 0; flex: 1; min-width: 110px; }
  .tabs small { font-size: 11px; }
}
@media (max-width: 600px) {
  .facts { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .facts div { padding: 8px; }
  .facts strong { font-size: 16px; }
  table, thead, tbody { display: block; }
  tr { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; border-bottom: 1px solid var(--mm-border); }
  th, td { padding: 6px; border: 0; white-space: normal; overflow-wrap: anywhere; }
  th:nth-child(n+4) { display: none; }
  td:nth-child(n+4) { grid-column: 2 / -1; color: var(--mm-muted); padding-top: 0; }
  td:only-child { grid-column: 1 / -1; }
}
</style>
