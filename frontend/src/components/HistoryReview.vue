<template>
  <section class="history" aria-label="历史订阅分组核对">
    <template v-if="reviewing && manualPlan">
      <div class="check-heading">
        <h3 ref="reviewTitle" tabindex="-1">核对 {{ draft.size }} 部影片的播放版本</h3>
        <p>以下是全部已选影片，包含筛选范围外的选择。只更新 MovieMuse 的播放关联，进度和收藏仍留在各自的 Jellyfin 条目上。</p>
      </div>
      <div class="check-list" tabindex="0" aria-label="本次确认清单">
        <div class="check-item" v-for="{ row, option } in manualPlan.entries" :key="row.id">
          <strong>{{ row.id }}</strong>
          <div class="description">
            <div class="metrics"><b>{{ formatOption(option) }}</b>
              <span>{{ duration(option.seconds) }}</span><span>{{ (option.bytes / 1e9).toFixed(2) }} GB</span>
              <span>原 ID {{ row.original_ref || '未关联' }} → {{ option.ref }}</span>
            </div>
            <small>{{ option.path }}</small>
            <small v-if="option.position || option.played || option.favorite" class="marks">
              {{ option.played ? '已看完' : '' }} {{ option.position ? '进度 ' + duration(option.position) : '' }} {{ option.favorite ? '已收藏' : '' }}
            </small>
          </div>
          <div class="check-buttons">
            <BaseButton size="sm" type="button" @click="editChoice(row)">修改</BaseButton>
            <BaseButton size="sm" type="button" variant="ghost" :aria-label="'移出清单 ' + row.id"
              @click="removeChoice(row.id)">移出清单</BaseButton>
          </div>
        </div>
      </div>
      <div class="actions">
        <small>{{ expired ? '试算已过期，请重新试算' : '每部提交前都会复查。保留所有文件和下载任务。' }}</small>
        <BaseButton type="button" @click="backToChoices">返回选择</BaseButton>
        <BaseButton type="button" variant="primary" :disabled="locked" @click="submitChoices">确认关联 {{ draft.size }} 部</BaseButton>
      </div>
    </template>
    <template v-else>
      <nav aria-label="历史核对分类">
        <button v-for="t in tiers.filter(entry => counts[entry.key])" :key="t.key" type="button" :aria-pressed="tier === t.key" @click="changeTier(t.key)">
          <span>{{ t.name }}</span><strong>{{ counts[t.key] || 0 }}</strong>
        </button>
      </nav>
      <select class="tier-select" aria-label="历史核对分类" :value="tier" @change="changeTier($event.target.value)">
        <option v-for="t in tiers.filter(entry => counts[entry.key])" :key="t.key" :value="t.key">{{ t.name }}（{{ counts[t.key] || 0 }}）</option>
      </select>
      <div class="heading filters-row">
        <p class="hint">{{ mode.hint }}</p>
        <div class="filters">
          <select v-if="isManual" v-model="filter" aria-label="手选处理方式">
            <option value="">全部待核对记录</option>
            <option value="choose">可选择版本 · {{ manualCount }}</option>
            <option value="picked">已勾选 · {{ draft.size }}</option>
            <option value="pending">待选版本 · {{ pending.length }}</option>
            <option value="review">暂缓 · {{ (counts.E || 0) - manualCount }}</option>
          </select>
          <input v-model.trim="search" type="search" aria-label="按番号筛选历史记录" placeholder="搜索本组番号">
        </div>
      </div>
      <div v-if="visible.length" class="workspace">
        <div class="records">
          <div class="record-head">
            <label v-if="(batch || isManual) && eligible.length">
              <input type="checkbox" :checked="all" :indeterminate="Boolean(checkedHere && !all)"
                :disabled="locked" @change="selectAll">全选当前可选 {{ eligible.length }} 部
            </label>
            <strong v-else>{{ mode.name }}</strong>
            <span>{{ visible.length }} 条</span>
          </div>
          <div ref="scroll" class="list" tabindex="0" aria-label="历史订阅明细">
            <div v-for="row in visible" :key="row.id" :class="['record', { active: row === current }]">
              <input v-if="batch && row.action === mode.action" v-model="selected" type="checkbox"
                :aria-label="'选择 ' + row.id" :value="row.id" :disabled="locked" @focus="inspect(row)">
              <input v-if="isManual && row.action === 'choose'" type="checkbox" :checked="draft.has(row.id)"
                :aria-label="'勾选 ' + row.id" :disabled="locked" @change="toggle(row, $event.target.checked)">
              <button type="button" :aria-pressed="row === current" @click="inspect(row)">
                <span><b>{{ row.id }}</b><small :class="{ ready: draft.get(row.id), pending: draft.has(row.id) && !draft.get(row.id) }">{{ short(row) }}</small></span>
                <small v-if="draft.get(row.id)" class="ready">{{ draftLabel(row) }}</small>
                <small v-else-if="row.target">{{ row.original_ref }} → {{ candidateFor(row)?.ref }}</small>
                <small v-else>{{ row.reason }}</small>
              </button>
            </div>
          </div>
        </div>
        <div v-if="current" :key="current.id" class="detail" aria-live="polite">
          <div class="heading">
            <h3>{{ current.id }}</h3>
            <StatusPill :tone="['conflict', 'incomplete'].includes(current.qb) ? 'danger' : 'neutral'">{{ current.qb_note }}</StatusPill>
          </div>
          <p>{{ current.reason }}</p>
          <small v-if="current.processing">{{ current.processing }}</small>
          <p v-for="path in current.active_paths" :key="path">当前生效版本 · {{ path }}</p>
          <div class="prior">
            <strong>原关联 · {{ stateLabel[current.jellyfin] || '未核实' }}</strong>
            <span v-if="current.original_ref">ID {{ current.original_ref }}</span>
            <small>{{ current.original_path || '未登记可用的本地路径' }}</small>
            <small v-if="current.wash === 'completed'">有已完成的洗版记录，确认前请核对版本。</small>
          </div>
          <p v-if="timeSpread >= 60" class="alert">候选时长相差 {{ duration(timeSpread) }}，请核对剪辑版本。各条目的进度与收藏独立保留。</p>
          <p v-if="!current.options.length" class="empty">没有通过核对的候选。保留现状，待媒体库信息更新后重新试算。</p>
          <fieldset v-else>
            <legend>{{ tier === 'E' ? '选择播放条目' : current.target ? '候选播放条目' : '当前播放条目' }} · {{ current.options.length }}</legend>
            <label v-for="option in current.options" :key="option.key"
              :class="['option', { selectable: manual && !option.blocked, chosen: option.key === choice }]">
              <input v-if="manual" :checked="choice === option.key" name="history-candidate" type="radio"
                :value="option.key" :disabled="locked || !!option.blocked" :aria-label="current.id + ' · ID ' + option.ref"
                @change="draft.set(current.id, option.key)">
              <span class="description">
                <span class="metrics"><b>{{ option.codec.toUpperCase() }}</b>
                  <span v-if="option.height">{{ option.height }}p</span>
                  <span>{{ duration(option.seconds) }}</span>
                  <span>{{ (option.bytes / 1e9).toFixed(2) }} GB</span>
                  <span>ID {{ option.ref }}</span>
                </span>
                <small>{{ option.path }}</small>
                <span class="metrics marks">
                  <span v-if="option.current">原 ID</span><span v-if="option.same_path">原路径</span>
                  <span v-if="option.download === 'original'">原哈希对应</span>
                  <span v-else-if="option.download === 'other'">其他下载对应</span>
                  <span v-if="option.favorite">已收藏</span><span v-if="option.played">已看完</span>
                  <span v-if="option.position">进度 {{ duration(option.position) }}</span>
                  <span v-if="option.blocked" class="alert">{{ option.blocked }}</span>
                </span>
              </span>
            </label>
          </fieldset>
          <p v-if="tier === 'E' && !manual && current.options.length">当前证据不足，暂不能改绑。请核实后再试算。</p>
        </div>
      </div>
      <p v-else class="empty">{{ search || filter ? '没有符合筛选条件的记录。' : '本组暂无记录。' }}
        <BaseButton v-if="search || filter" type="button" size="sm" @click="changeTier(tier)">清除筛选</BaseButton>
      </p>
      <div class="actions">
        <small v-if="expired" class="alert">试算已过期，请重新核对。</small>
        <div v-else-if="isManual" class="counts" aria-live="polite">
          <strong>已勾选 {{ draft.size }} 部</strong>
          <span>已选版本 {{ draft.size - pending.length }} 部</span>
          <span v-if="pending.length" class="pending">待选版本 {{ pending.length }} 部</span>
          <span v-if="hiddenCount">筛选外 {{ hiddenCount }} 部</span>
        </div>
        <small v-else>仅显示 ID 前 8 位。保留所有文件、下载任务及 Jellyfin 的观看记录。</small>
        <template v-if="batch && eligible.length">
          <BaseButton type="button" :disabled="locked || !selected.length" @click="selected = []">清空选择</BaseButton>
          <BaseButton type="button" variant="primary" :disabled="locked || !decision"
            @click="confirmSelection">{{ mode.submit }}（{{ selected.length }}）</BaseButton>
        </template>
        <template v-if="isManual">
          <BaseButton type="button" :disabled="locked || !draft.size" @click="draft.clear()">清空选择</BaseButton>
          <BaseButton v-if="pending.length" type="button" variant="primary" :disabled="locked"
            @click="editChoice(pending[0])">继续选版本</BaseButton>
          <BaseButton v-else type="button" variant="primary" :disabled="locked || !manualPlan"
            @click="openReview">核对已选（{{ draft.size }}）</BaseButton>
        </template>
      </div>
    </template>
  </section>
</template>

<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { BaseButton, StatusPill } from './ui'
import { candidateFor, defaultTier, historyDecision, manualDecision, tiers, visibleHistory } from '../lib/historyReview.mjs'

const props = defineProps({
  plan: { type: Object, required: true }, locked: Boolean, expired: Boolean,
  initialSearch: { type: String, default: '' }, initialTier: { type: String, default: '' }
})
const emit = defineEmits(['confirm'])
const stateLabel = { absent: '无登记 ID', missing: '旧 ID 已失效', changed: '原 ID 指向其他路径', exact: 'ID 与路径相符' }
const rows = computed(() => props.plan.subscriptions)
const counts = computed(() => props.plan.summary.tiers || {})
const tier = ref('A')
const search = ref('')
const filter = ref('')
const focused = ref('')
const selected = ref([])
// Membership means selected. A null value still requires an explicit version.
const draft = reactive(new Map())
const reviewing = ref(false)
const reviewTitle = ref(null)
const scroll = ref(null)
const mode = computed(() => tiers.find(t => t.key === tier.value))
const isManual = computed(() => tier.value === 'E')
const pending = computed(() => rows.value.filter(r => draft.get(r.id) === null))
const visible = computed(() => {
  const selectedOnly = ['picked', 'pending'].includes(filter.value)
  const results = visibleHistory(rows.value, tier.value, search.value, selectedOnly ? '' : filter.value)
  if (!selectedOnly) return results
  return results.filter(r => filter.value === 'picked' ? draft.has(r.id) : draft.get(r.id) === null)
})
const current = computed(() => visible.value.find(r => r.id === focused.value) || visible.value[0])
const choice = computed(() => draft.get(current.value?.id))
const manualCount = computed(() => rows.value.filter(r => r.tier === 'E' && r.action === 'choose').length)
const timeSpread = computed(() => {
  const lengths = current.value?.options.map(o => o.seconds) || []
  return tier.value === 'E' && lengths.length > 1 ? Math.max(...lengths) - Math.min(...lengths) : 0
})
const batch = computed(() => ['A','B','C'].includes(tier.value))
const manual = computed(() => current.value?.action === 'choose')
const eligible = computed(() => visible.value.filter(r => r.action === mode.value.action))
const checkedHere = computed(() => isManual.value ? eligible.value.filter(r => draft.has(r.id)).length : selected.value.length)
const hiddenCount = computed(() => draft.size - checkedHere.value)
const all = computed(() => eligible.value.length > 0 && checkedHere.value === eligible.value.length)
const decision = computed(() => historyDecision(props.plan, tier.value, visible.value, selected.value))
const manualPlan = computed(() => manualDecision(props.plan, draft))

function formatOption(option) {
  return [option.codec.toUpperCase(), option.height && option.height + 'p'].filter(Boolean).join(' ')
}
function draftLabel(row) {
  const option = candidateFor(row, draft.get(row.id))
  return option ? formatOption(option) + ' · ID ' + option.ref : ''
}
function short(row) {
  if (row.action === 'keep') return row.tier === 'A' ? '已校正' : '保留'
  if (row.action === 'review') return '暂缓'
  if (draft.has(row.id)) return draft.get(row.id) ? '已选版本' : '待选版本'
  if (row.tier === 'E') return row.options.length + ' 个候选'
  return row.tier === 'A' ? '可校正' : '待确认'
}
function duration(seconds) {
  const pad = n => String(n).padStart(2, '0')
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60].map(pad).join(':')
}
function inspect(row) { focused.value = row.id }
function changeTier(key) { tier.value = key; search.value = ''; filter.value = '' }
function toggle(row, checked) {
  if (!checked) draft.delete(row.id)
  else if (!draft.has(row.id)) draft.set(row.id, null)
  inspect(row)
}
function selectAll() {
  if (!isManual.value) {
    selected.value = all.value ? [] : eligible.value.map(r => r.id)
    return
  }
  const remove = all.value
  for (const row of eligible.value) {
    if (remove) draft.delete(row.id)
    else if (!draft.has(row.id)) draft.set(row.id, null)
  }
}
async function editChoice(row) {
  reviewing.value = false
  changeTier('E')
  await nextTick()
  inspect(row)
  await nextTick()
  scroll.value?.querySelector('button[aria-pressed=true]')?.focus()
}
function removeChoice(id) {
  draft.delete(id)
  if (!draft.size) backToChoices()
}
async function openReview() {
  if (props.locked || !manualPlan.value) return
  reviewing.value = true
  await nextTick()
  reviewTitle.value?.focus()
}
function backToChoices() {
  if (!reviewing.value) return false
  reviewing.value = false
  nextTick(() => scroll.value?.querySelector('button[aria-pressed=true]')?.focus())
  return true
}
function submitChoices() {
  if (reviewing.value && manualPlan.value && !props.locked) emit('confirm', manualPlan.value.body)
}
defineExpose({ hasDraft: computed(() => draft.size > 0 && !props.expired), backToChoices })
function confirmSelection() {
  const value = decision.value
  if (value && !props.locked && window.confirm(value.message)) emit('confirm', value.body)
}
watch([tier, search, filter, () => props.plan.token, () => props.locked], () => {
  selected.value = []
  focused.value = ''
  if (scroll.value) scroll.value.scrollTop = 0
})
watch([() => props.initialSearch, () => props.initialTier], ([query, key]) => {
  tier.value = defaultTier(rows.value, key, query)
  filter.value = ''
  search.value = query
}, { immediate: true })
</script>

<style scoped>
.history { display: flex; flex-direction: column; flex: 1; min-height: 0; gap: 12px; }
.records, .detail, .description { display: grid; gap: 10px; min-width: 0; grid-template-columns: minmax(0, 1fr); }
h3, p { margin: 0; }
h3 { font-size: 17px; }
p, small, .record-head, .prior { font-size: 13px; color: var(--mm-muted); line-height: 1.6; }
.heading, .actions, .record-head, .record button > span, .metrics, .prior { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.heading, .record-head, .record button > span { justify-content: space-between; }
.filters { display: flex; flex-wrap: wrap; gap: 8px; min-width: 0; }
input[type=search], select { min-height: 36px; padding: 0 12px; border: 1px solid var(--mm-border); background: var(--mm-control-bg); border-radius: var(--mm-radius-sm); color: var(--mm-text); max-width: 100%; }
input { accent-color: var(--mm-primary); }
input[type=checkbox], input[type=radio] { width: 16px; height: 16px; flex: none; margin: 0; }
input:enabled, select:enabled { cursor: pointer; }
input[type=search] { cursor: text; }
.tier-select { display: none; }
nav { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; }
nav button { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 4px; min-height: 44px;
  padding: 10px 12px; font-weight: 600; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-sm);
  background: var(--mm-control-bg); color: var(--mm-text); font-size: 13px; text-align: left; cursor: pointer; }
nav button[aria-pressed=true] { border-color: var(--mm-primary); background: var(--mm-primary-soft); }
nav strong { font-size: 16px; }
.workspace { display: grid; grid-template-columns: minmax(240px, 32%) minmax(0, 1fr); gap: 18px; flex: 1; min-height: 210px; }
.records { border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); overflow: hidden; gap: 0;
  grid-template-rows: auto minmax(0, 1fr); min-height: 0; }
.record-head { padding: 10px 14px; background: var(--mm-surface); }
.record-head label { display: flex; align-items: center; gap: 10px; color: var(--mm-text); cursor: pointer; }
.list, .detail, .check-list { overflow: auto; overscroll-behavior: contain; min-height: 0; }
.record { display: flex; gap: 10px; align-items: center; padding: 0 12px; border-top: 1px solid var(--mm-border); border-left: 3px solid transparent; }
.record:hover { background: var(--mm-surface); }
.record.active { background: var(--mm-primary-soft); border-left-color: var(--mm-primary); }
.record button { text-align: left; flex: 1; min-width: 0; padding: 10px 0; background: transparent; border: 0; color: var(--mm-text); cursor: pointer; }
.record button > small { display: block; text-overflow: ellipsis; overflow: hidden; white-space: nowrap; }
.record b { font-size: 14px; }
.detail { align-content: start; padding-right: 4px; }
.prior { background: var(--mm-surface); border-radius: var(--mm-radius-sm); padding: 10px 12px; gap: 4px 12px; }
.prior small { flex-basis: 100%; }
fieldset { display: grid; gap: 8px; min-width: 0; margin: 0; padding: 0; border: 0; }
legend { font-size: 13px; padding: 0 0 6px; font-weight: 600; }
.option { background: var(--mm-card-bg); border-radius: var(--mm-radius-sm); display: flex; align-items: center; gap: 12px; padding: 12px; border: 1px solid var(--mm-border); min-width: 0; }
.option.selectable { cursor: pointer; }
.option.chosen, .option.selectable:hover { border-color: var(--mm-primary); }
.option.chosen { background: var(--mm-primary-soft); }
.description { gap: 4px; }
small { overflow-wrap: anywhere; }
.metrics { font-size: 13px; font-variant-numeric: tabular-nums; }
.marks { color: var(--mm-muted); font-size: 12px; }
.marks:empty { display: none; }
.alert { color: var(--mm-danger); }
.empty { padding: 18px; background: var(--mm-surface); border-radius: var(--mm-radius-sm); }
.actions { border-top: 1px solid var(--mm-border); padding-top: 12px; justify-content: flex-end; margin-top: auto; }
.actions small, .counts { margin-right: auto; }
.counts, .check-buttons { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.counts { font-size: 13px; color: var(--mm-muted); }
.counts strong { color: var(--mm-text); }
.pending { color: var(--mm-warning); }
.ready { color: var(--mm-success); }
.check-heading p { margin-top: 6px; }
.check-heading h3:focus { outline: none; }
.check-list { flex: 0 1 auto; min-height: 120px; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); }
.check-item { display: grid; grid-template-columns: minmax(100px, 13%) minmax(0, 1fr) auto;
  align-items: center; gap: 12px; padding: 14px 16px; font-size: 14px; overflow-wrap: anywhere; }
.check-item + .check-item { border-top: 1px solid var(--mm-border); }
.check-item:hover { background: var(--mm-surface); }
@media (max-width: 900px) {
  nav { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (min-width: 761px) and (max-height: 770px) {
  .history, .detail { gap: 8px; }
  .prior, .option { padding: 8px 10px; }
  nav button { min-height: 38px; padding: 6px 10px; }
}
@media (max-width: 760px) {
  .history { flex: none; gap: 10px; }
  .workspace { grid-template-columns: minmax(0, 1fr); gap: 12px; flex: none; }
  nav { display: none; }
  .tier-select { display: block; color: var(--mm-primary); font-weight: 600; }
  .list { max-height: 185px; }
  .filters { width: 100%; flex-wrap: nowrap; }
  .filters select { width: 47%; padding: 0 4px; }
  .filters input { min-width: 0; flex: 1; }
  .actions { position: sticky; bottom: 0; z-index: 1; background: var(--mm-card-bg);
    padding: 10px 0 max(10px, env(safe-area-inset-bottom)); }
  .actions small, .counts { flex-basis: 100%; }
  .detail, .check-list { overflow: visible; }
  .check-list { flex: none; min-height: 0; }
  .check-item { grid-template-columns: minmax(0, 1fr); padding: 12px; gap: 6px; }
  .check-buttons { justify-content: flex-end; }
}
</style>
