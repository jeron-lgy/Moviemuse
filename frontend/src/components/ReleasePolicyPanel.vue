<template>
  <section class="policy" aria-labelledby="policy-title">
    <header>
      <div>
        <h3 id="policy-title">标准库选种与智能洗版</h3>
        <p>新订阅使用以下顺序。每部影片只保留一个 Jellyfin 播放条目。</p>
      </div>
      <span v-if="saved" class="flag" :class="{ enabled: saved.settings.automatic && saved.automatic_subscriptions }">
        {{ saved.settings.automatic ? (saved.automatic_subscriptions ? '自动洗版已开启' : '自动订阅已暂停') : '自动洗版未开启' }}
      </span>
    </header>
    <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
    <NoticeBanner v-if="notice">{{ notice }}</NoticeBanner>
    <div v-if="!saved"><BaseButton type="button" :disabled="busy" @click="load">{{ busy ? '读取中…' : '重新读取' }}</BaseButton></div>
    <template v-else>
      <div class="policy-grid">
        <div class="policy-order">
          <label>选种策略
            <select :value="draft.preset" @change="selectPreset($event.target.value)">
              <option v-for="preset in saved.presets" :key="preset.key" :value="preset.key">{{ preset.name }}</option>
            </select>
          </label>
          <p>{{ explanations[draft.preset] }}</p>
          <ol>
            <li v-for="(tier, index) in draft.order" :key="tier">
              <span class="rank">{{ index + 1 }}</span><b>{{ tier }}</b>
              <button type="button" :disabled="index === 0" :aria-label="'上移' + tier" @click="move(index,-1)">↑</button>
              <button type="button" :disabled="index === draft.order.length - 1" :aria-label="'下移' + tier" @click="move(index,1)">↓</button>
            </li>
          </ol>
        </div>
        <div class="rules">
          <h4>同级比较</h4>
          <p>先比清晰度，再比{{ draft.prefer_seeders ? '做种人数、原片体积' : '原片体积、做种人数' }}。体积和做种人数仅影响首次选种。</p>
          <label class="seeders">最低做种人数
            <input v-model.number="draft.minimum_seeders" type="number" min="1" max="100000" step="1">
          </label>
          <BaseSwitch v-model="draft.prefer_seeders" label="同清晰度优先做种人数" />
          <BaseSwitch v-model="draft.higher_resolution" label="同级允许升级分辨率" />
          <BaseSwitch v-model="draft.keep_chinese" label="保护原片自带的中字" />
          <p>生成的 AI 字幕单独记录。自动洗版始终保留做种源，拒绝降低画面尺寸、减少音轨或替换时长不符的影片。</p>
          <h4>自动洗版范围</h4>
          <BaseSwitch v-model="draft.automatic" label="从启用后新加入的标准库订阅开始" />
          <p>跟随自动订阅时刻检查。通过验收并等到播放空闲后才切换视频和字幕，保留旧播放版本。关闭后停止追踪，再开启时仅加入后续新订阅。</p>
          <p>当前追踪 {{ saved.following.length }} 部 · 正在洗版 {{ saved.upgrading.length }} 部</p>
          <details v-if="saved.following.length || saved.upgrading.length">
            <summary>查看范围</summary>
            <p>{{ [...saved.upgrading, ...saved.following].join('、') }}</p>
          </details>
          <label>保护名单
            <textarea v-model="protect" rows="2" placeholder="输入番号，用空格、逗号或换行分隔"></textarea>
          </label>
          <p>保护名单内的影片不会自动换版。已有订阅、旧做种和非托管文件不会被接管。</p>
        </div>
      </div>
      <div class="actions">
        <span v-if="dirty" class="unsaved">策略尚未保存</span>
        <BaseButton type="button" :disabled="busy" @click="load">恢复已保存策略</BaseButton>
        <BaseButton type="button" variant="primary" :disabled="busy || !dirty" @click="save">保存洗版策略</BaseButton>
      </div>
      <section class="simulate">
        <h4>模拟试算</h4>
        <p>使用当前页面的规则。示例不联网，输入番号仅查询该片资源。试算不会订阅、下载或更换文件。</p>
        <div class="actions">
          <input v-model.trim="code" aria-label="试算番号" placeholder="输入一个番号" @keydown.enter.prevent="simulate(false)">
          <BaseButton type="button" :disabled="busy" @click="simulate(true)">试算示例</BaseButton>
          <BaseButton type="button" variant="primary" :disabled="busy || !code" @click="simulate(false)">按番号试算</BaseButton>
        </div>
        <div v-if="result" class="outcome" aria-live="polite">
          <strong>{{ result.demo ? '示例' : result.av }} · {{ result.selected ? (result.upgrade ? '可选升级' : '首选') + ' ' + result.selected.label : result.upgrade ? '保留旧版' : '暂无匹配' }}</strong>
          <p v-if="result.previous">原片 {{ result.previous.label }} · {{ result.previous.height || '未知' }}p</p>
          <p v-if="result.upgrade && !result.managed && !result.demo">该片不在自动洗版范围内，试算仅供比较。</p>
          <div v-if="result.results.length" class="table-scroll">
            <table>
              <thead><tr><th>版本阶梯</th><th>清晰度</th><th>大小</th><th>做种</th><th>判断</th></tr></thead>
              <tbody>
                <tr v-for="(row, i) in result.results" :key="i" :class="{ chosen: i === 0 && row.allowed }">
                  <td>{{ row.tier }} · {{ row.label }}</td>
                  <td>{{ row.height ? row.height + 'p' : '未知' }}</td>
                  <td>{{ row.size_mb ? (row.size_mb / 1024).toFixed(2) + ' GB' : '未知' }}</td>
                  <td>{{ row.seeders }}</td>
                  <td>{{ i === 0 && row.allowed ? '首选 · ' : '' }}{{ row.reason }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p>实际下载前还会检查私有单片、文件格式、任务归属与重复种子。站点未标注的版本可能无法识别。</p>
        </div>
      </section>
    </template>
  </section>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { api, postJson } from '../lib/api'
import { BaseButton, BaseSwitch, NoticeBanner } from './ui'

const props = defineProps({ initialCode: { type: String, default: '' } })
const saved = ref(null)
const draft = ref({})
const protect = ref('')
const code = ref(props.initialCode)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const result = ref(null)
const base = '/api/subscriptions/standard/'
const explanations = {
  smart: '先比版本，LTX 优先。同版本优先原生中字。',
  balanced: '优先全部中字版本，再比较无中字版本。',
  quality: '清晰度优先，分辨率相同再比较版本阶梯。',
  compact: '优先中字，同级选体积较小的资源，达到 4K 后停止洗版。',
  custom: '从上到下依次比较，越靠前越优先。上下移动即可调整。'
}
const values = computed(() => ({ ...draft.value,
  protect: [...new Set(protect.value.toUpperCase().split(/[\s,，、]+/).filter(Boolean))].sort() }))
const dirty = computed(() => saved.value && JSON.stringify(values.value) !== JSON.stringify(saved.value.settings))
watch([values, code], () => { result.value = null })
watch(() => props.initialCode, v => { code.value = v })

function selectPreset(key) {
  draft.value.preset = key
  if (key !== 'custom') draft.value.order = [...saved.value.presets.find(v => v.key === key).order]
}
function move(i, n) {
  const order = draft.value.order
  order.splice(i + n, 0, ...order.splice(i, 1))
  draft.value.preset = 'custom'
}
function apply(data) {
  saved.value = data
  draft.value = { ...data.settings, order: [...data.settings.order] }
  protect.value = data.settings.protect.join('、')
}
async function run(fn) {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try { await fn() } catch (e) { error.value = e.message || '操作未完成' }
  finally { busy.value = false }
}
function load() {
  return run(async () => apply(await api(base + 'policy')))
}
function save() {
  const enable = values.value.automatic && !saved.value.settings.automatic
  if (enable && !window.confirm('确认启用后续新订阅的自动洗版？符合条件时会下载新资源，验收通过后替换托管播放视频和字幕，占用额外流量及空间。原做种和旧播放版本保留。')) return
  if (!values.value.automatic && saved.value.settings.automatic && !window.confirm('关闭后停止当前追踪，再开启只会追踪之后的新订阅。确认关闭？')) return
  return run(async () => {
    apply(await postJson(base + 'policy', { settings: values.value, revision: saved.value.revision, confirm_future: enable }))
    notice.value = '策略已保存'
  })
}
function simulate(demo) {
  if (!demo && !code.value) return
  result.value = null
  return run(async () => {
    const key = JSON.stringify([code.value, values.value])
    const data = await postJson(base + 'simulate', { demo, av: code.value, settings: values.value })
    if (key === JSON.stringify([code.value, values.value])) result.value = data
  })
}
onMounted(load)
</script>

<style scoped>
.policy { display: grid; gap: 20px; min-width: 0; border-top: 1px solid var(--mm-border); padding-top: 24px; }
header, .actions, .seeders { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.actions { justify-content: flex-end; }
.actions input { flex: 1 1 160px; min-width: 0; }
h3, h4, p, ol { margin: 0; }
p { color: var(--mm-muted); font-size: 13px; line-height: 1.65; }
h3 { font-size: 18px; }
h4 { font-size: 15px; }
.flag, .rank { padding: 4px 10px; border-radius: 99px; background: var(--mm-surface); font-size: 12px; color: var(--mm-muted); }
.enabled, .chosen { color: var(--mm-success); background: var(--mm-success-soft); }
.unsaved { color: var(--mm-warning); font-size: 13px; margin-right: auto; }
.policy-grid { display: grid; gap: 28px; grid-template-columns: minmax(270px, 4fr) minmax(300px, 5fr); }
.policy-order, .rules, .simulate, .outcome { display: grid; gap: 12px; min-width: 0; align-content: start; }
label:not(.seeders):not(.mm-switch) { display: grid; gap: 6px; }
.rules .mm-switch { display: inline-flex; align-items: center; gap: 10px; }
input, textarea, select { border: 1px solid var(--mm-border); color: var(--mm-text); background: var(--mm-control-bg); border-radius: var(--mm-radius-sm); padding: 8px 10px; width: 100%; }
.seeders input { width: 100px; }
ol { padding: 0; list-style: none; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); overflow: hidden; }
li { display: flex; align-items: center; gap: 8px; padding: 7px 12px; }
li + li { border-top: 1px solid var(--mm-border); }
li b { flex: 1; font-weight: var(--mm-font-weight-medium); }
.rank { width: 32px; text-align: center; }
li button { border: 1px solid var(--mm-border); border-radius: 7px; width: 30px; height: 28px; cursor: pointer; }
li button:disabled { opacity: .3; cursor: default; }
li button:hover:enabled { color: var(--mm-primary); border-color: var(--mm-primary); }
.simulate { border-top: 1px solid var(--mm-border); padding-top: 20px; }
.table-scroll { overflow-x: auto; }
table { width: 100%; text-align: left; font-size: 13px; }
td, th { padding: 9px 12px; white-space: nowrap; border-bottom: 1px solid var(--mm-border); }
@media (max-width: 950px) { .policy-grid { grid-template-columns: 1fr; } }
</style>
