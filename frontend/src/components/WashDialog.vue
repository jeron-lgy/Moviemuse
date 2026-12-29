<template>
  <dialog ref="box" aria-labelledby="wash-heading" class="wash-box" @cancel.prevent="close" @click.self="close">
    <section>
      <header>
        <div><small>版本对比</small><h2 id="wash-heading">洗版 · {{ av }}</h2></div>
        <BaseButton type="button" :disabled="saving" @click="close">关闭</BaseButton>
      </header>
      <template v-if="done">
        <NoticeBanner>{{ done }}</NoticeBanner>
        <footer><BaseButton @click="close">完成</BaseButton><BaseButton variant="primary" @click="tasks">查看任务</BaseButton></footer>
      </template>
      <template v-else-if="confirming && selected">
        <h3>{{ data.candidate_only ? '确认独立下载' : '确认下载并在验收后洗版' }}</h3>
        <div class="summary">
          <b>{{ selected.title }}</b>
          <p>{{ describe(selected) }} · {{ size(selected) }} · {{ selected.seeders }} 人做种</p>
        </div>
        <p>{{ data.candidate_only
          ? '当前影片缺少完整的托管记录。候选会下载至独立目录并保留做种，不会转码、入库或替换当前影片。'
          : '下载到独立目录。视频和字幕验收通过后，等待播放空闲再切换。保留旧播放版本和做种源。' }}</p>
        <footer>
          <BaseButton :disabled="saving" @click="confirming=false">返回比较</BaseButton>
          <BaseButton variant="primary" :disabled="saving" @click="submit">{{ saving ? '提交中…' : data.candidate_only ? '确认只下载' : '确认下载并洗版' }}</BaseButton>
        </footer>
      </template>
      <template v-else>
        <div class="modes" aria-label="洗版方式">
          <button v-for="choice in modes" :key="choice[0]" type="button" :aria-pressed="mode===choice[0]"
            :disabled="saving || starting" @click="compare(choice[0])">{{ choice[1] }}</button>
        </div>
        <div v-if="data" class="summary">
          <b>当前版本　{{ describe(data.previous) }}</b>
          <p>{{ data.origin }} · {{ data.candidate_only ? '仅可独立下载，保留原版' : '验收通过并空闲后切换' }}</p>
        </div>
        <NoticeBanner v-if="data?.blocked">{{ data.blocked }}</NoticeBanner>
        <p v-if="loading" role="status">正在查询资源，仅比较版本…</p>
        <p v-else-if="data && !data.results.length">暂未找到资源，可以持续追踪。</p>
        <div v-else-if="data" class="choices" role="radiogroup" aria-label="候选版本">
          <label v-for="(item, index) in data.results" :key="item.torrent_id + '-' + index"
            :class="{chosen: selected === item, disabled: !item.allowed}">
            <input type="radio" name="wash-choice" :checked="selected===item" :disabled="!item.allowed" @change="selected=item">
            <span>
              <b>{{ item.title }}</b>
              <small>{{ describe(item) }} · {{ size(item) }} · {{ item.seeders }} 人做种</small>
              <small>{{ item.reason }}</small>
            </span>
          </label>
        </div>
        <p v-if="watch" class="hint">
          已追踪{{ label(watch.mode) }} · {{ watchText }}{{ watch.expires ? ' · 到期 ' + new Date(watch.expires*1000).toLocaleDateString() : '' }}
          <br>{{ schedule }}，下载仍需确认。<span v-if="watch.checked">上次检查 {{ new Date(watch.checked*1000).toLocaleString() }}</span>
        </p>
        <p v-else class="hint">持续追踪会{{ schedule }}，下载仍需确认。不会改变全局洗版策略。</p>
        <footer>
          <BaseButton v-if="watch" :disabled="saving" @click="track(false)">停止追踪</BaseButton>
          <BaseButton v-else-if="data && !data.blocked" :disabled="saving || loading" @click="track(true)">持续追踪</BaseButton>
          <BaseButton :disabled="loading || saving" @click="compare(mode)">重新查询</BaseButton>
          <BaseButton variant="primary" :disabled="!selected || loading || saving" @click="confirming=true">{{ data?.candidate_only ? '独立下载' : '开始洗版' }}</BaseButton>
        </footer>
      </template>
      <NoticeBanner v-if="error" tone="error" role="alert">{{ error }}</NoticeBanner>
    </section>
  </dialog>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref, shallowRef } from 'vue'
import { BaseButton, NoticeBanner } from './ui'
import { postJson } from '../lib/api'

const props = defineProps({ av: { type: String, required: true } })
const emit = defineEmits(['close', 'changed', 'tasks'])
const modes = [['smart','智能洗版'], ['chinese','优先中字'], ['4k','优先 4K']]
const label = key => modes.find(([id]) => id === key)?.[1] || ''
const box = ref(null)
const mode = ref('smart')
const data = shallowRef(null)
const selected = shallowRef(null)
const watch = ref(null)
const cron = ref('')
const schedule = computed(() => {
  const daily = cron.value.match(/^(\d{1,2}) (\d{1,2}) \* \* \*$/)
  if (daily) return '每天 ' + daily[2].padStart(2, '0') + ':' + daily[1].padStart(2, '0') + ' 查找资源'
  return cron.value ? '按计划查找资源（' + cron.value + '）' : '定时查找资源'
})
const starting = ref(true)
const loading = ref(true)
const saving = ref(false)
const confirming = ref(false)
const done = ref('')
const error = ref('')
const watchText = computed(() => ({ waiting:'等待更优资源', found: '发现 ' + watch.value?.count + ' 个候选',
  checking:'正在检查', retry:'等待下次重试', paused:'关联待核对' })[watch.value?.status] || '')
let sequence = 0

function describe(item) {
  if (!item) return '资料不完整'
  return [item.label, item.height ? item.height + 'p' : '清晰度未知'].join(' · ')
}
function size(item) {
  return item.size_mb ? (item.size_mb / 1024).toFixed(1) + ' GB' : '大小未知'
}
function call(action, payload = {}) {
  return postJson('/api/subscriptions/standard/wash', { action, av:props.av, mode:mode.value, ...payload })
}
async function compare(key) {
  const id = ++sequence
  mode.value = key
  data.value = selected.value = null
  error.value = ''
  loading.value = true
  try {
    const result = await call('compare')
    if (id !== sequence) return
    data.value = result
    selected.value = result.results.find(item => item.allowed) || null
  } catch (err) {
    if (id === sequence) error.value = err.message || '查询失败'
  } finally {
    if (id === sequence) loading.value = false
  }
}
async function track(enable) {
  saving.value = true
  error.value = ''
  try {
    const result = await call(enable ? 'follow' : 'stop')
    watch.value = result.watch
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally { saving.value = false }
}
async function submit() {
  const choice = selected.value
  if (!choice || saving.value || !confirming.value) return
  saving.value = true
  error.value = ''
  try {
    const result = await call('submit', { confirmed:true, binding:data.value.binding, expires:data.value.expires,
      candidate_only:data.value.candidate_only, torrent_id:choice.torrent_id, identity:choice.identity })
    done.value = result.candidate_only ? '独立下载已提交，保留原版。' : '洗版已提交，当前版本仍可播放。'
    emit('changed')
  } catch (err) {
    confirming.value = false
    selected.value = data.value = null
    error.value = err.message || '请先核对任务进度，再重新查询。'
    emit('changed')
  } finally { saving.value = false }
}
function close() {
  if (!saving.value) emit('close')
}
function tasks() {
  emit('tasks', props.av)
  close()
}
onMounted(async () => {
  box.value.showModal()
  try {
    const status = await call('status')
    watch.value = status.watch
    cron.value = status.cron || ''
  } catch (err) {
    error.value = err.message
  }
  starting.value = false
  if (box.value?.open) compare(watch.value?.mode || mode.value)
})
onBeforeUnmount(() => { sequence++ ; box.value?.close() })
</script>

<style scoped>
.wash-box { position:fixed; inset:0; margin:auto; border:1px solid var(--mm-border); border-radius:var(--mm-radius-lg); color:var(--mm-text); background:var(--mm-card-bg); width:min(620px,95vw); max-height:92dvh; box-shadow:var(--mm-menu-shadow); padding:0; }
.wash-box::backdrop { background:var(--mm-overlay-bg); }
section { padding:clamp(14px,3vw,24px); display:grid; gap:14px; min-width:0; overflow-wrap:anywhere; }
header, footer, .modes { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
header { justify-content:space-between; }
footer { justify-content:flex-end; }
h2 { font-size:20px; font-weight:700; }
h3, b { font-weight:600; }
p, label, button { font-size:14px; line-height:1.5; }
small, .hint, .summary p { display:block; font-size:13px; color:var(--mm-muted); }
.summary, .choices label { background:var(--mm-surface); border-radius:var(--mm-radius-md); padding:11px 14px; }
.modes { background:var(--mm-surface); padding:4px; border-radius:var(--mm-radius-md); gap:2px; }
.modes button { flex:1; padding:8px 3px; border-radius:var(--mm-radius-sm); color:var(--mm-muted); cursor:pointer; }
.modes button[aria-pressed=true] { color:var(--mm-text); font-weight:600; background:var(--mm-card-bg); box-shadow:var(--mm-shadow); }
.choices { display:grid; gap:6px; max-height:38dvh; overflow:auto; overscroll-behavior:contain; }
.choices label { display:flex; gap:10px; align-items:start; background:var(--mm-card-bg); border:1px solid var(--mm-border); cursor:pointer; }
.choices label.chosen { border-color:var(--mm-primary); background:var(--mm-primary-soft); }
.choices label.disabled { color:var(--mm-muted); cursor:default; }
input { accent-color:var(--mm-primary); margin-top:5px; }
</style>
