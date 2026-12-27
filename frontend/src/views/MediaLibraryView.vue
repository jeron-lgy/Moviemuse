<template>
  <section class="library">
    <header class="bar">
      <div class="flexible">
        <h1>封面媒体库</h1>
        <p>合并 Jellyfin 与最近一次本地扫描 · 同一路径只显示一次</p>
      </div>
      <RouterLink to="/duplicates">重复视频扫描</RouterLink>
      <BaseButton :disabled="!!busy" @click="load(true)"><RefreshCw :size="15" /> 同步媒体库</BaseButton>
    </header>
    <nav class="bar tabs" aria-label="媒体范围">
      <button v-for="(label, key) in tabs" :key="key" :aria-pressed="tab === key" @click="change(key)">
        {{ label }} <b>{{ counts[key] }}</b>
      </button>
    </nav>
    <NoticeBanner v-for="n in data.notes" :key="n">{{ n }}</NoticeBanner>
    <NoticeBanner v-if="notice">{{ notice }}</NoticeBanner>
    <NoticeBanner v-if="failure" tone="error">{{ failure }}</NoticeBanner>
    <section class="sync bar" aria-label="Jellyfin 删除联动">
      <div class="flexible">
        <strong>Jellyfin 删除联动</strong>
        <p v-if="data.coverage?.observed != null">已跟踪 {{ data.coverage.observed }} 条播放路径 · 有历史转码记录 {{ data.coverage.history }} 条 · 关联独立原片 {{ data.coverage.linked }} 条<span v-if="data.automatic"> · 纳入自动核对 {{ data.coverage.armed }} 条</span></p>
        <p>{{ data.automatic ? '每 5 分钟核对。仅处理启用后已跟踪且两次确认缺失的唯一原片和种子。' : '当前只生成待清理记录。同步媒体库会补齐可核实的历史关联。' }}关联不明的记录需手动核对。</p>
      </div>
      <button role="switch" :aria-checked="!!data.automatic" aria-label="自动回收原片和移除 qB 种子" class="auto-switch" :disabled="!!busy || data.automatic == null" @click="setAutomatic">
        <i aria-hidden="true"></i>自动回收原片和移除 qB 种子 · {{ data.automatic ? '已开' : '已关' }}
      </button>
    </section>
    <div v-if="tab === 'pending'" class="info">每 5 分钟核对已关联的播放文件与 Jellyfin 条目。两者都消失才列入这里。保留原片可忽略这次记录，清理前会再次核实。</div>
    <div v-if="tab === 'trash'" class="info">移入回收站不会释放磁盘空间。保留至少 7 天，之后可手动彻底删除。恢复会尝试重新添加原种并保持停止。Jellyfin 已自行删除的文件无法从这里恢复。</div>
    <div v-if="tab === 'blocks'" class="info">按番号拦截新订阅、自动下载和洗版。解除后可重新订阅，不会立即发起下载。</div>
    <div class="bar">
      <label class="search flexible"><Search :size="16" /><input v-model.trim="query" placeholder="搜索番号、片名或路径" type="search" /></label>
      <template v-if="media">
        <select v-model="filter" aria-label="筛选影片">
          <option value="">全部状态</option><option value="standard">标准库</option><option value="hash">有关联种子记录</option>
          <option value="watched">已看</option><option value="unseen">未看</option><option value="favorite">已收藏</option>
          <option value="scan">本地扫描</option><option value="av1">AV1</option><option value="selected">已勾选</option>
          <option value="original">已关联独立原片</option><option value="history">历史转码记录</option><option value="reason">需手动核对</option>
        </select>
        <select v-model="order" aria-label="排序">
          <option value="date">最新入库</option><option value="size">文件从大到小</option><option value="av">按番号分组</option>
        </select>
      </template>
    </div>
    <div v-if="media" class="bar actions">
      <BaseButton size="sm" :disabled="!!busy || !visible.length" @click="choose(visible)">全选本页</BaseButton>
      <BaseButton size="sm" :disabled="!!busy || !matches.length" @click="choose(matches)">全选筛选结果 ({{ matches.length }})</BaseButton>
      <button :disabled="!!busy" @click="chosen.clear()">清空</button>
      <strong class="flexible">已选 {{ chosen.size }} 项</strong>
      <select v-model="mode" aria-label="清理范围" :disabled="!!busy || tab === 'pending'">
        <option value="playback">仅移除播放版</option>
        <option value="source">保留成品，清理原片和种子</option>
        <option value="all">整部清理，含原片和种子</option>
      </select>
      <label><input type="checkbox" v-model="block" :disabled="!!busy"> 不再下载</label>
      <BaseButton variant="danger" :disabled="!!busy || !chosen.size" @click="preview">预览清理</BaseButton>
    </div>
    <p v-if="busy" class="empty" role="status">{{ busy }}</p>
    <p v-else-if="!matches.length" class="empty">{{ empty }}</p>
    <div v-if="media" class="gallery">
      <article v-for="c in visible" :key="c.key" :class="{ selected: chosen.has(c.key) }">
        <button class="pick" :aria-pressed="chosen.has(c.key)" :aria-label="'选择 ' + (c.av || c.name)" :disabled="!!busy" @click="toggle(c)">
          <div class="art">
            <ImageOff :size="32" />
            <img v-if="!c.pending" loading="lazy" :src="'/api/library/cover/' + c.key" alt="" @error="$event.target.hidden = true">
            <span class="mark"><Check v-if="chosen.has(c.key)" :size="17" /></span>
            <span v-if="c.watched || c.favorite" class="watched">{{ c.favorite ? '收藏' : '已看' }}</span>
            <span v-if="c.versions > 1" class="versions">{{ c.versions }} 个版本</span>
          </div>
          <strong>{{ c.av || c.name }}</strong>
          <div class="line" :title="c.name">{{ c.name }}</div>
          <div class="line">{{ [c.standard && '标准库', c.hash && 'qB', c.codec?.toUpperCase(), size(c.size)].filter(Boolean).join(' · ') }}</div>
          <div v-if="c.binding" class="line" :title="c.reason || c.binding">{{ c.binding }}{{ c.reason && !c.pending ? ' · 手动核对' : '' }}</div>
          <p v-if="c.pending" class="warn">{{ c.reason }}</p>
        </button>
        <details><summary>{{ c.pending ? '已移除播放版' : c.links.length ? '路径与硬链接' : '文件详情' }}</summary>
          <p>{{ c.path }}</p><p v-for="link in c.links" :key="link">同一文件 · {{ link }}</p>
          <p v-if="c.original">关联原片 · {{ c.original }}</p>
          <p v-if="c.history && c.history !== c.original">历史输入 · {{ c.history }}（仅供核对）</p>
          <p v-if="c.reason">{{ c.reason }}</p>
          <p v-if="c.hash">qB · {{ c.hash }}</p>
          <button v-if="c.av" :disabled="!!busy" @click="manage('block', c, '将 ' + c.av + ' 加入不再下载名单？')">不再下载</button>
          <button v-if="c.pending" :disabled="!!busy" @click="manage('dismiss', c, '保留原片和种子，忽略这条删除记录？')">忽略并保留</button>
        </details>
      </article>
    </div>
    <template v-else>
      <article v-for="r in visible" :key="r.key || r.av" class="record bar">
        <div class="flexible">
          <strong>{{ r.av || r.path }} · {{ date(r.created) }}</strong>
          <template v-if="tab === 'trash'">
            <p v-if="r.automatic">Jellyfin 删除联动 · 已自动回收原片和备份种子</p>
            <p>{{ r.path }}</p>
            <p>{{ r.state === 'recycled' ? date(r.purge_at) + ' 后可彻底删除' : '操作中断，请复核' }} {{ r.hash ? ' · 含种子备份' : '' }} {{ r.missing ? ' · 播放版已在外部删除' : '' }}</p>
            <details><summary>共 {{ r.files.length }} 个文件</summary><p v-for="f in r.files" :key="f.path">{{ f.role }} · {{ f.path }}</p></details>
          </template>
        </div>
        <template v-if="tab === 'trash'">
          <BaseButton v-if="r.state !== 'purging'" :disabled="!!busy" @click="manage('restore', r, '按原路径恢复清单中的文件和相关订阅，并尝试恢复原种？')">恢复</BaseButton>
          <BaseButton v-if="['recycled','purging'].includes(r.state)" variant="danger" :disabled="!!busy || data.at < r.purge_at" @click="manage('purge', r, '彻底删除回收文件和种子备份，无法撤销。确认继续？')">彻底删除</BaseButton>
        </template>
        <BaseButton v-else :disabled="!!busy" @click="manage('unblock', r, '解除 ' + r.av + ' 的下载限制？')">解除</BaseButton>
      </article>
    </template>
    <footer class="bar">
      <span class="flexible">{{ matches.length }} 项</span>
      <BaseButton :disabled="page <= 1" @click="page--">上一页</BaseButton>{{ page }} / {{ pages }}
      <BaseButton :disabled="page >= pages" @click="page++">下一页</BaseButton>
    </footer>
    <dialog ref="dialog" @cancel="busy && $event.preventDefault()" aria-label="核对清理清单">
      <header><h2>{{ review.token ? '核对清理清单' : '清理结果' }}</h2>
        <p v-if="review.token">将回收 {{ review.items.length }} 项。种子先备份再移除，订阅和不再下载规则以清单为准。硬链接仍可能占用空间。</p>
        <p v-else>已回收 {{ review.done?.length }} 项 {{ review.warning }}</p>
        <p v-if="review.skipped?.length">跳过 {{ review.skipped.length }} 项</p>
      </header>
      <div class="sheet">
        <p v-for="s in review.skipped" :key="s.path" class="warn">{{ s.reason }} · {{ s.path }}</p>
        <section v-for="i in review.items" :key="i.path">
          <strong>{{ i.av || i.path }} · {{ i.files.length }} 个文件</strong>
          <p v-if="i.hash">移除 qB 种子 {{ i.hash }}</p>
          <p v-if="i.unsubscribe || i.block">{{ i.unsubscribe ? '取消对应订阅' : '' }} {{ i.block ? '加入不再下载' : '' }}</p>
          <p v-if="i.missing">Jellyfin 已删除的播放版无法恢复</p>
          <p v-for="f in i.files" :key="f.path">{{ f.role }} · {{ size(f.size) }} {{ f.links > 1 ? ' · 硬链接 ' + f.links : '' }} · {{ f.path }}</p>
        </section>
      </div>
      <footer class="bar">
        <span class="flexible">{{ busy || failure }}</span>
        <BaseButton :disabled="!!busy" @click="dialog.close()">关闭</BaseButton>
        <BaseButton v-if="review.token && review.items.length" variant="danger" :disabled="!!busy" @click="commit">确认回收 {{ review.items.length }} 项</BaseButton>
      </footer>
    </dialog>
  </section>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { Check, ImageOff, RefreshCw, Search } from '@lucide/vue'
import { api, postJson } from '../lib/api'

const tabs = { all: '全部影片', duplicates: '重复版本', pending: 'Jellyfin 待清理', trash: '回收站', blocks: '不再下载' }
const tab = ref('all'), data = ref({ items: [], blocks: [], trash: [] }), query = ref(''), filter = ref(''), order = ref('date')
const busy = ref(''), failure = ref(''), notice = ref(''), page = ref(1), chosen = ref(new Set())
const block = ref(false), mode = ref('playback'), dialog = ref(null), review = ref({})
const media = computed(() => !['trash','blocks'].includes(tab.value))
const groups = computed(() => {
  const all = data.value.items.filter(c => !c.pending)
  return { all, duplicates: all.filter(c => c.versions > 1), pending: data.value.items.filter(c => c.pending),
    trash: data.value.trash, blocks: data.value.blocks }
})
const counts = computed(() => Object.fromEntries(Object.entries(groups.value).map(([k,v]) => [k,v.length])))
const matches = computed(() => {
  const q = query.value.toLowerCase()
  const items = groups.value[tab.value].filter(c => {
    if (q && ![c.av,c.path,c.name].join(' ').toLowerCase().includes(q)) return false
    if (filter.value === 'av1') return c.codec === 'av1'
    if (filter.value === 'selected') return chosen.value.has(c.key)
    if (filter.value === 'unseen') return c.ids.length && !c.watched
    return !filter.value || c[filter.value]
  })
  if (!media.value) return items
  return items.sort((a,b) => order.value === 'size' ? b.size-a.size : order.value === 'av' ?
    a.group.localeCompare(b.group) || b.size-a.size : b.date.localeCompare(a.date))
})
const visible = computed(() => matches.value.slice((page.value-1)*40, page.value*40))
const pages = computed(() => Math.max(1,Math.ceil(matches.value.length / 40)))
const empty = computed(() => query.value || filter.value ? '没有符合条件的记录' :
  ({ all: '请先同步 Jellyfin 或在重复视频中扫描播放库', duplicates: '未发现重复版本', pending: '没有待核对的删除记录', trash: '回收站为空', blocks: '尚未限制下载' })[tab.value])
watch([filter,query,order], () => { page.value = 1 })
watch(pages, n => { page.value = Math.min(n, page.value) })
const size = n => n ? (n >= 1073741824 ? (n/1073741824).toFixed(2)+' GB' : Math.ceil(n/1024/1024)+' MB') : ''
const date = t => new Date(t*1000).toLocaleString()
function choose(items) { for (const c of items) chosen.value.add(c.key) }
function toggle(c) { if (!chosen.value.delete(c.key)) chosen.value.add(c.key) }
function change(key) {
  if (busy.value) return
  tab.value = key
  chosen.value.clear()
  query.value = filter.value = notice.value = ''
  order.value = key === 'duplicates' ? 'av' : 'date'
  page.value = 1
  mode.value = key === 'pending' ? 'all' : 'playback'
  block.value = false
}
async function run(label, action) {
  if (busy.value) return
  failure.value = ''
  busy.value = label
  try { await action() } catch (e) { failure.value = e.message }
  finally { busy.value = '' }
}
async function reload(refresh) {
  data.value = await api('/api/library' + (refresh ? '?refresh=true' : ''))
  chosen.value.clear()
}
function load(refresh) { return run('正在读取媒体和做种记录…', () => reload(refresh)) }
function setAutomatic() {
  const enabled = !data.value.automatic
  if (enabled && !window.confirm('确认启用自动回收？\n仅处理此后跟踪到的唯一关联。播放文件消失且 Jellyfin 条目持续不存在时，会备份并移除 qB 种子，将原片移入回收站。移动文件或在其他应用删除也可能触发。\n保留订阅、工作副本和配套文件。历史待清理记录仍需手动确认。')) return
  return run('正在保存删除联动设置…', async () => {
    const result = await postJson('/api/library/automatic', { enabled, confirm:true })
    data.value.automatic = result.automatic
    notice.value = enabled ? '已启用，将从本次同步开始跟踪。' : '自动回收已关闭。'
    await reload(true)
  })
}
function preview() {
  return run('正在核对路径、任务和种子…', async () => {
    review.value = await postJson('/api/library/preview', { keys: [...chosen.value], mode: mode.value, block: block.value })
    dialog.value.showModal()
  })
}
function commit() {
  return run('正在逐项复核并回收，请勿重复操作…', async () => {
    review.value = await postJson('/api/library/commit', { token: review.value.token, confirm: true })
    await reload(true)
  })
}
function manage(action, r, prompt) {
  if (!window.confirm([prompt, r.path].filter(Boolean).join('\n'))) return
  return run('正在处理…', async () => {
    const result = await postJson('/api/library/manage', { action, key:r.key || r.av, origin:r.origin, confirm:true })
    notice.value = result.warning || '操作完成'
    await reload(false)
  })
}
onMounted(async () => {
  const params = new URLSearchParams(window.location.search)
  await load(params.has('scan'))
  if (params.has('scan') && sessionStorage.reviewPaths) {
    const paths = new Set(JSON.parse(sessionStorage.reviewPaths))
    choose(groups.value.all.filter(c => paths.has(c.path)))
    filter.value = 'selected'
    notice.value = '已带入扫描选择 ' + chosen.value.size + ' / ' + paths.size + ' 项。请核对清理范围。'
    sessionStorage.removeItem('reviewPaths')
  } else if (params.has('item')) {
    choose(groups.value.all.filter(c => c.ids.includes(params.get('item'))))
    filter.value = 'selected'
  }
})
</script>

<style scoped>
.sync { background:var(--mm-surface); padding:14px 16px; border-radius:var(--mm-radius-md); }
.sync p { color:var(--mm-muted); font-size:13px; margin-top:4px; }
.auto-switch { display:flex; gap:9px; align-items:center; font-size:13px; }
.auto-switch i { flex:none; background:var(--mm-muted); width:36px; height:21px; padding:3px; border-radius:16px; }
.auto-switch i::before { content:""; display:block; width:15px; height:15px; border-radius:50%; background:white; }
.auto-switch[aria-checked=true] i { background:var(--mm-primary); }
.auto-switch[aria-checked=true] i::before { transform:translateX(15px); }
.library { display:grid; gap:18px; min-width:0; font-size:14px; color:var(--mm-text); }
.bar { display:flex; flex-wrap:wrap; gap:12px; align-items:center; }
.flexible { flex:1; min-width:120px; overflow-wrap:anywhere; }
h1,h2 { font-size:24px; font-weight:700; }
p,.line,summary { font-size:13px; line-height:1.6; color:var(--mm-muted); overflow-wrap:anywhere; }
a,details button,.actions>button:not([class]) { color:var(--mm-primary); }
button,summary { cursor:pointer; }
button:disabled { opacity:.55; cursor:default; }
.tabs { border-bottom:1px solid var(--mm-border); gap:22px; }
.tabs button { padding:10px 0; font-weight:600; border-bottom:3px solid transparent; }
.tabs [aria-pressed=true] { color:var(--mm-primary); border-color:currentColor; }
.tabs b { margin-left:5px; font-size:12px; }
select,.search,.record,article { background:var(--mm-card-bg); border:1px solid var(--mm-border); border-radius:var(--mm-radius-md); }
select,.search { padding:9px 13px; border-radius:var(--mm-radius-sm); }
.search { display:flex; align-items:center; gap:8px; }
.search input { width:100%; min-width:0; outline:none; }
.search:focus-within { border-color:var(--mm-primary); }
.actions,.info { padding:12px; background:var(--mm-surface); border-radius:var(--mm-radius-md); }
.actions { position:sticky; top:8px; z-index:2; box-shadow:var(--mm-shadow-soft); }
input { accent-color:var(--mm-primary); }
.gallery { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,204px),1fr)); gap:16px; align-items:start; }
.gallery article { overflow:hidden; min-width:0; }
.selected { box-shadow:0 0 0 2px var(--mm-primary); background:var(--mm-primary-soft); }
.pick { display:block; text-align:left; width:100%; }
.art { position:relative; aspect-ratio:1.48; background:var(--mm-image-bg); display:grid; place-items:center; color:var(--mm-muted); }
.art img { position:absolute; inset:0; width:100%; height:100%; object-fit:contain; }
.mark,.watched,.versions { position:absolute; color:white; background:#14141acc; border-radius:6px; padding:3px 6px; font-size:12px; }
.mark { display:grid; place-items:center; left:9px; top:9px; width:23px; height:23px; padding:0; border:2px solid white; }
.selected .mark { background:var(--mm-primary); }
.watched { top:9px; right:9px; }
.versions { bottom:9px; right:9px; }
.pick strong,.line,details { display:block; padding:0 12px; white-space:nowrap; text-overflow:ellipsis; overflow:hidden; }
.pick strong { margin:10px 0 3px; }
details { white-space:normal; padding:9px 12px; }
details button { display:block; padding-top:6px; }
.record { padding:14px; }
.empty { text-align:center; padding:36px; color:var(--mm-muted); }
dialog { margin:auto; color:var(--mm-text); background:var(--mm-card-bg); width:min(760px,94vw); border-radius:16px; padding:22px; }
dialog[open] { display:grid; gap:18px; max-height:86vh; grid-template-rows:auto 1fr auto; }
dialog::backdrop { background:var(--mm-overlay-bg); }
.sheet { min-height:0; overflow:auto; }
.sheet section,.sheet .warn { padding:12px 0; border-bottom:1px solid var(--mm-border); }
.warn { color:var(--mm-danger); }
@media(max-width:650px) {
  .library > header p { display:none; }
  .library > header a { display:none; }
  .bar { gap:8px; }
  .tabs { gap:15px; flex-wrap:nowrap; overflow-x:auto; white-space:nowrap; }
  .tabs button { padding:5px 0; }
  h1 { font-size:20px; }
  .actions { position:static; padding:8px; }
  .actions strong { min-width:60px; font-size:12px; }
  .actions select { flex:1; max-width:100%; }
  select,.search { font-size:12px; padding:6px; }
  .search { min-width:100%; }
  .gallery { grid-template-columns:repeat(2,minmax(0,1fr)); gap:9px; }
  .library { gap:12px; }
}
</style>
