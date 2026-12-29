<template>
  <section class="subscriptions-view" @click="closeActionMenu">
    <PageHeader kicker="订阅管理" title="订阅" description="追踪资源、下载和洗版进度。入库后仍可继续追踪新版。">
      <template #actions>
        <BaseButton type="button" @click="refetchAll">刷新</BaseButton>
        <BaseButton v-if="trial?.resident" type="button" @click="router.push('/system?tab=strategy')">洗版策略</BaseButton>
        <BaseButton v-if="trial?.resident" type="button" :disabled="!!busyId" @click="toggleAutomatic">
          {{ trial.automatic ? '暂停自动订阅' : '开启自动订阅' }}
        </BaseButton>
        <BaseButton v-if="failedChecks.length || checkingLibrary" type="button" :disabled="checkingLibrary"
          title="仅重新查询查重失败的订阅，不发起下载或派发" @click="recheckLibrary">
          {{ checkingLibrary ? '查重中…' : `重新查重（${failedChecks.length}）` }}
        </BaseButton>
        <BaseButton type="button" :disabled="cleanupBusy" @click="cleanupDirtySubscriptions">
          {{ cleanupBusy ? '清理中' : '清理异常订阅' }}
        </BaseButton>
        <BaseButton v-if="!preview" variant="primary" type="button" :disabled="downloadingPending" @click="downloadPending">
          {{ downloadingPending ? '执行中' : '一键下载订阅中' }}
        </BaseButton>
      </template>
    </PageHeader>

    <div v-if="trial?.resident" class="resident-status">
      <span>{{ trial.automatic ? '自动订阅已开启' : '自动订阅已暂停' }} · {{ trial.waiting || 0 }} 部等待自动匹配</span>
      <BaseButton v-if="attentionCount" size="sm" @click="showAttention">待处理 {{ attentionCount }} 部</BaseButton>
    </div>
    <NoticeBanner v-else-if="trial">{{ trial.av }} {{ trial.message }}{{ trial.phase === 'armed' ? (trial.standard ? ' 已有订阅可单独选择「下载到标准库」。' : ' · 从搜索页手动订阅新番号并勾选「单片实测」。已有订阅仅检查资源。') : '' }}</NoticeBanner>
    <NoticeBanner v-else-if="preview">订阅预览 · 修改仅保存在开发副本。可检查 Jellyfin 和 MTeam，不会推送下载。</NoticeBanner>
    <NoticeBanner v-if="notice">{{ notice }}</NoticeBanner>
    <NoticeBanner v-if="error" tone="error">{{ error.message }}</NoticeBanner>
    <nav class="top-tabs">
      <button :class="{ active: mainTab === 'av' }" type="button" @click="mainTab = 'av'">
        订阅番号 <span>{{ avItems.length }}</span>
      </button>
      <button :class="{ active: mainTab === 'actress' }" type="button" @click="mainTab = 'actress'">
        订阅女优 <span>{{ actressItems.length }}</span>
      </button>
      <input v-model.trim="filterText" class="subscription-filter" type="search" autocomplete="off"
        aria-label="筛选已有订阅" placeholder="搜已订阅的番号、片名或演员">
    </nav>

    <div v-if="filterText" class="filter-summary">
      <span>匹配 {{ filteredAvs.length }} 条影片、{{ filteredActresses.length }} 位演员</span>
      <BaseButton type="button" @click="router.push({ path: '/subscription-search', query: { q: filterText, type: mainTab } })">去全站搜索</BaseButton>
    </div>

    <section v-if="mainTab === 'av'" class="tab-panel">
      <div v-if="!isLoading && (!filterText || trial?.resident)" class="state-tabs">
        <button v-for="state in avStates" :key="state.key" :class="{ active: avState === state.key }" type="button" @click="avState = state.key">
          {{ state.label }} <span>{{ state.count }}</span>
        </button>
        <select v-if="trial?.resident" v-model="scope" class="scope-filter" aria-label="订阅范围" @change="avState = 'all'">
          <option value="all">更多筛选</option>
          <optgroup label="订阅范围">
            <option value="standard">标准库</option>
            <option value="history">历史入库与订阅</option>
          </optgroup>
          <optgroup label="处理阶段">
            <option value="downloading">下载中</option>
            <option value="original">原片可播</option>
            <option value="washing">洗版中</option>
            <option value="review">待处理</option>
          </optgroup>
        </select>
      </div>

      <BaseCard as="div" class="empty" v-if="isLoading">正在读取订阅番号...</BaseCard>
      <BaseCard as="div" class="empty" v-else-if="filteredAvs.length === 0">{{ filterText ? '没有匹配的影片订阅。' : '这个状态暂时没有番号。' }}</BaseCard>
      <div v-else class="card-grid">
        <SubscriptionMovieCard
          @dismiss="closeActionMenu"
          v-for="item in filteredAvs"
          :key="item.id"
          :item="item"
          :cover-url="proxyImage(item.cover, item)"
          :actors="actresses(item)"
          :status-note="item.presentation ? '' : displayStatusNote(item)"
          @detail="openDetail"
          @actor="openActress"
        >
          <template v-if="item.presentation" #status>
            <div class="state-line">
              <StatusPill :tone="statusTone(item.presentation.key)">{{ item.presentation.label }}</StatusPill>
              <span v-if="item.presentation.scope === 'history'">历史{{ item.presentation.tier ? ' · ' + item.presentation.tier : '' }}</span>
              <span v-else-if="item.standard_progress?.upgrade">旧版可播</span>
              <strong v-if="item.presentation.percent != null">{{ item.presentation.percent }}%</strong>
              <BaseButton v-if="trial?.resident && !item.standard_phase && (inLibrary(item) || item.wash_watch)"
                class="wash-entry" size="sm" type="button" @click.stop="manualWash = item.id">
                {{ item.wash_watch?.status === 'found' ? '洗版 · 有候选' : item.wash_watch ? '洗版 · 追踪中' : '洗版' }}
              </BaseButton>
              <small>{{ item.standard_phase === 'held' ? item.download_message : item.presentation.note }}</small>
              <button v-if="item.wash_candidate_task" class="candidate-link" type="button"
                @click.stop="navigate(taskLink({id:item.id,standard_task_id:item.wash_candidate_task}))">查看已下载候选</button>
            </div>
          </template>
          <template #menu>
            <div v-if="!item.standard_phase" class="more-menu" @click.stop>
              <button class="more-trigger" type="button" aria-label="更多操作" @click.stop="toggleActionMenu(item.id)">
                <span></span><span></span><span></span>
              </button>
              <div v-if="actionMenuId === item.id" class="more-panel" @click.stop>
                <button v-if="trial?.resident && inLibrary(item)" type="button" @click="navigate({ path: '/system', query: { tab: 'strategy', av: item.id } })">洗版试算</button>
                <button v-if="trial?.resident && item.presentation?.tier" type="button" @click="showMaintenance(item.id)">查看关联</button>
                <button type="button" @click="setAvStatus(item, 'pending')">重新订阅</button>
              </div>
            </div>
          </template>

          <template #actions>
            <template v-if="item.standard_phase || (trial?.standard && trial.av === item.id && !['done', 'skipped'].includes(trial.phase))">
              <BaseButton v-if="item.standard_resume && !item.standard_task_id" type="button" :disabled="!!busyId" @click.stop="resumeStandard(item)">重新核对</BaseButton>
              <BaseButton v-else-if="trial?.resident && (item.standard_item_id || inLibrary(item))" type="button" @click.stop="navigate(filmLink(item))">查看影片</BaseButton>
              <BaseButton variant="primary" type="button" @click.stop="navigate(taskLink(item))">{{ (item.standard_phase || trial.phase) === 'held' ? '核对任务' : '查看任务' }}</BaseButton>
            </template>
            <template v-else-if="trial?.resident && item.presentation?.key === 'review'">
              <BaseButton variant="primary" type="button" @click.stop="showMaintenance(item.id)">核对记录</BaseButton>
              <BaseButton variant="danger" type="button" :disabled="busyId === item.id" @click.stop="removeAv(item)">取消订阅</BaseButton>
            </template>
            <template v-else-if="itemDisplayStatus(item) === 'in_library'">
              <BaseButton v-if="trial?.resident" variant="primary" type="button" @click.stop="navigate(filmLink(item))">查看影片</BaseButton>
              <BaseButton v-else variant="primary" type="button" :disabled="busyId === item.id" @click.stop="openWashDialog(item)">洗版</BaseButton>
              <BaseButton variant="danger" type="button" :disabled="busyId === item.id" @click.stop="removeAv(item)">取消订阅</BaseButton>
            </template>
            <template v-else-if="itemDisplayStatus(item) === 'washing'">
              <BaseButton variant="primary" type="button" disabled>洗版中</BaseButton>
              <BaseButton variant="danger" type="button" :disabled="busyId === item.id" @click.stop="cancelWash(item)">取消洗版</BaseButton>
            </template>
            <template v-else>
              <BaseButton v-if="trial?.standard && trial.phase === 'armed' && item.standard_available"
                variant="primary" type="button" :disabled="!!busyId" @click.stop="standardDownload(item)">下载到标准库</BaseButton>
              <BaseButton variant="primary" type="button" :disabled="busyId === item.id" @click.stop="downloadAv(item)">{{ preview ? '检查资源' : '下载' }}</BaseButton>
              <BaseButton variant="danger" type="button" :disabled="busyId === item.id" @click.stop="removeAv(item)">取消订阅</BaseButton>
            </template>
          </template>
        </SubscriptionMovieCard>
      </div>
    </section>

    <section v-else class="tab-panel">
      <BaseCard as="div" class="empty" v-if="isActressLoading">正在读取订阅女优...</BaseCard>
      <BaseCard as="div" class="empty" v-else-if="filteredActresses.length === 0">{{ filterText ? '没有匹配的演员订阅。' : '还没有订阅女优。' }}</BaseCard>
      <div v-else class="actress-grid">
        <BaseCard as="article" class="actress-card" padding="none" v-for="item in filteredActresses" :key="item.id">
          <CoverActions @dismiss="closeActionMenu">
            <button class="actress-cover" :aria-label="'查看作品 ' + item.name" type="button" @click="openActress(item)">
              <img v-if="actressCover(item)" :class="{ 'is-work-cover': isLatestWorkCover(item) }" :src="actressCoverUrl(item)" alt="" loading="lazy">
              <span v-else>暂无封面</span>
            </button>
            <template #menu>
              <div class="more-menu" @click.stop>
                <button class="more-trigger" type="button" aria-label="更多操作" @click.stop="toggleActressMenu(item.id)">
                  <span></span><span></span><span></span>
                </button>
                <div v-if="actressMenuId === item.id" class="more-panel" @click.stop>
                  <button type="button" @click="openSubscribeLatestDialog(item)">一键订阅</button>
                  <button type="button" @click="openConfig(item)">配置</button>
                </div>
              </div>
            </template>
            <template #actions>
              <BaseButton type="button" @click="openActress(item)">查看番号</BaseButton>
              <BaseButton variant="danger" type="button" :disabled="busyId === item.id" @click="removeActress(item)">取消</BaseButton>
            </template>
          </CoverActions>
          <div class="actress-body">
            <h3>{{ actressName(item) }}</h3>
            <p>{{ item.id }} · {{ item.since_date || '未设置日期' }} 后</p>
            <p>{{ item.include_vr ? '包含 VR' : '不订阅 VR' }} · {{ item.poll_enabled === false ? '暂停轮询' : '正在轮询' }}</p>
          </div>
        </BaseCard>
      </div>
    </section>

    <div v-if="configActress" class="modal-mask" @click.self="configActress = null">
      <BaseCard as="form" class="config-modal" @submit.prevent="saveActressConfig">
        <button class="modal-close" type="button" @click="configActress = null">x</button>
        <h2>编辑 {{ configActress.name || configActress.id }}</h2>
        <label>
          <span>限制日期</span>
          <input v-model="actressForm.since_date" type="date">
        </label>
        <BaseSwitch v-model="actressForm.poll_enabled" label="启用轮询" />
        <BaseSwitch v-model="actressForm.include_vr" label="订阅 VR" />
        <div class="modal-actions">
          <BaseButton type="button" @click="configActress = null">取消</BaseButton>
          <BaseButton variant="primary" type="submit" :disabled="busyId === configActress.id">保存</BaseButton>
        </div>
      </BaseCard>
    </div>

    <div v-if="subscribeLatestTarget" class="modal-mask" @click.self="subscribeLatestTarget = null">
      <BaseCard as="form" class="config-modal" @submit.prevent="confirmSubscribeLatest">
        <button class="modal-close" type="button" @click="subscribeLatestTarget = null">x</button>
        <h2>一键订阅 {{ actressName(subscribeLatestTarget) }}</h2>
        <p class="modal-hint">默认只订阅限制日期之后新增的番号。</p>
        <label>
          <span>限制日期</span>
          <input v-model="subscribeLatestForm.since_date" type="date">
        </label>
        <BaseSwitch v-model="subscribeLatestForm.include_vr" label="订阅 VR" />
        <div class="modal-actions">
          <BaseButton type="button" @click="subscribeLatestTarget = null">取消</BaseButton>
          <BaseButton variant="primary" type="submit" :disabled="busyId === subscribeLatestTarget.id">确认订阅</BaseButton>
        </div>
      </BaseCard>
    </div>

    <div v-if="washTarget" class="modal-mask" @click.self="washTarget = null">
      <BaseCard as="section" class="wash-modal">
        <button class="modal-close" type="button" @click="washTarget = null">x</button>
        <h2>洗版 {{ washTarget.id }}</h2>
        <p>选择本次洗版目标，系统会加入对应的轮询任务。</p>
        <div class="wash-actions">
          <BaseButton variant="primary" type="button" :disabled="busyId === washTarget.id" @click="confirmWash('chinese')">洗版中文</BaseButton>
          <BaseButton type="button" :disabled="busyId === washTarget.id" @click="confirmWash('4k')">洗版 4K</BaseButton>
        </div>
      </BaseCard>
    </div>

    <WashDialog v-if="manualWash" :av="manualWash" @close="manualWash=''" @changed="refetchAll"
      @tasks="id => navigate(taskLink({id}))" />
    <MovieDetailDialog
      v-if="detailItem"
      :item="detailItem"
      @close="detailItem = null"
      @subscribe-av="downloadAv"
      @actor="openActress"
      @maker="openMaker"
      @recommend="openDetail"
    />
  </section>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import MovieDetailDialog from '../components/MovieDetailDialog.vue'
import WashDialog from '../components/WashDialog.vue'
import CoverActions from '../components/CoverActions.vue'
import { subscriptionTabs, matchesTab, inLibrary, filmLink, reviewLink } from '../lib/filmNavigation.mjs'
import { taskLink, resumeUrl } from '../lib/taskLinks.mjs'
import { StatusPill } from '../components/ui'
import SubscriptionMovieCard from '../components/SubscriptionMovieCard.vue'
import { api, postJson } from '../lib/api'
import { imageProxyUrl } from '../lib/images'
import { standardNote } from '../lib/standardProgress.mjs'

const saved = window.history.state?.subscriptionFilters || {}
const mainTab = ref(saved.tab || 'av')
const route = useRoute()
const scope = ref(saved.scope || 'all')
function navigate(target) {
  const subscriptionFilters = { tab: mainTab.value, scope: scope.value, state: avState.value, text: filterText.value }
  window.history.replaceState({ ...window.history.state, subscriptionFilters }, '')
  closeActionMenu()
  return router.push(target)
}
function showMaintenance(id) {
  return navigate(reviewLink(id))
}
function statusTone(key) {
  if (key === 'review') return 'danger'
  if (['original', 'library'].includes(key)) return 'success'
  return key === 'waiting' ? 'neutral' : 'primary'
}
const filterText = ref(saved.text ?? (typeof route.query.q === 'string' ? route.query.q : ''))
const router = useRouter()
const avState = ref('subscribing')
const busyId = ref('')
const notice = ref('')
const downloadingPending = ref(false)
const checkingLibrary = ref(false)
const cleanupBusy = ref(false)
const configActress = ref(null)
const detailItem = ref(null)
const actionMenuId = ref('')
const actressMenuId = ref('')
const washTarget = ref(null)
const manualWash = ref('')
const subscribeLatestTarget = ref(null)
const actressProfiles = ref({})
const actressForm = reactive({ since_date: '', poll_enabled: true, include_vr: false })
const subscribeLatestForm = reactive({ since_date: '', include_vr: false })

const avQuery = useQuery({
  queryKey: ['subscriptions', 'av'],
  queryFn: () => api('/api/subscriptions/av'),
  staleTime: 300_000,
  refetchInterval: query => query.state.data?.single_trial?.resident || ['checking', 'adding', 'downloading', 'stage', 'processing', 'publish', 'indexing']
    .includes(query.state.data?.single_trial?.phase) ? 15000 : false
})

const actressQuery = useQuery({
  queryKey: ['subscriptions', 'actress'],
  queryFn: () => api('/api/subscriptions/actress'),
  staleTime: 300_000,
  refetchInterval: false
})

const isLoading = computed(() => avQuery.isLoading.value)
const preview = computed(() => avQuery.data.value?.subscription_preview === true)
const trial = computed(() => avQuery.data.value?.single_trial)
// Preserve bookmarks and notifications that used the old subscription review URL.
watch([() => route.query.review, () => route.query.av], ([review, av]) => {
  if (typeof review === 'string' && /^(1|[A-E])$/.test(review)) {
    router.replace(reviewLink(typeof av === 'string' ? av : '', review))
  }
}, { immediate: true })
const isActressLoading = computed(() => actressQuery.isLoading.value)
const error = computed(() => avQuery.error.value || actressQuery.error.value)
const avItems = computed(() => sortBySubscribedAt(avQuery.data.value?.subscriptions || []))
const attentionCount = computed(() => avItems.value.filter(item => item.presentation?.key === 'review').length)
function showAttention() {
  mainTab.value = 'av'
  filterText.value = ''
  avState.value = 'all'
  scope.value = 'review'
}
const failedChecks = computed(() => avItems.value.filter(item =>
  item.download_status === 'dedupe_error' && itemDisplayStatus(item) !== 'in_library'
))
const actressItems = computed(() => sortBySubscribedAt(actressQuery.data.value?.subscriptions || []))

function sortBySubscribedAt(items) {
  return [...items].sort((a, b) => Number(b?.subscribed_at || 0) - Number(a?.subscribed_at || 0))
}

watch(() => trial.value?.resident, enabled => {
  avState.value = enabled ? (saved.state || 'all') : 'subscribing'
}, { immediate: true })
const avStates = computed(() => trial.value?.resident
  ? subscriptionTabs.map(([key, label]) => ({ key, label, count: scopedAvs.value.filter(item => itemMatchesState(item, key)).length }))
  : [
  { key: 'subscribing', label: '订阅中', count: avItems.value.filter((item) => itemDisplayStatus(item) === 'subscribing').length },
  { key: 'in_library', label: '已入库', count: avItems.value.filter((item) => itemDisplayStatus(item) === 'in_library').length },
  { key: 'washing', label: '洗版中', count: avItems.value.filter((item) => itemDisplayStatus(item) === 'washing').length }
])

function searchKey(text) {
  return String(text || '').normalize('NFKC').toLowerCase().replace(/[\s_-]+/g, '')
}

const filterKey = computed(() => searchKey(filterText.value))
const scopedAvs = computed(() => avItems.value.filter((item) => {
  if (trial.value?.resident && scope.value !== 'all') {
    const view = item.presentation || {}
    if (view.scope !== scope.value && view.key !== scope.value &&
        !(scope.value === 'washing' && item.wash_watch)) return false
  }
  if (!filterText.value) return true
  return [item.id, item.title, ...actresses(item).map(actor => actor.name)]
    .some(value => searchKey(value).includes(filterKey.value))
}))
const filteredAvs = computed(() => filterText.value && !trial.value?.resident ? scopedAvs.value :
  scopedAvs.value.filter(item => itemMatchesState(item, avState.value)))
const filteredActresses = computed(() => actressItems.value.filter(item =>
  !filterText.value || [item.id, actressName(item), item.name, item.dmm_name]
    .some(value => searchKey(value).includes(filterKey.value))
))

function washStatus(item) {
  const wash = item?.wash && typeof item.wash === 'object' ? item.wash : null
  return String(wash?.status || '').toLowerCase()
}

function itemDisplayStatus(item) {
  if (item?.display_status) return item.display_status
  if (['requested', 'downloading', 'error'].includes(washStatus(item))) return 'washing'
  if (String(item?.library_status || '').toLowerCase() === 'in_library' && (item?.library_confirmed_at || item?.jellyfin_item_id)) return 'in_library'
  return 'subscribing'
}

function itemMatchesState(item, state) {
  if (trial.value?.resident) return matchesTab(item, state)
  return itemDisplayStatus(item) === state
}

watch(
  [actressItems, mainTab],
  ([items, tab]) => {
    if (tab === 'actress') hydrateActressProfiles(items)
  },
  { immediate: true }
)

function refetchAll() {
  avQuery.refetch()
  actressQuery.refetch()
}

function proxyImage(url, item = null, options = {}) {
  return imageProxyUrl(url, item, options)
}

function actorAssetId(item) {
  return `actor-${item?.id || item?.javdb_id || item?.dmm_name || item?.name || 'unknown'}`
}

function actressProfile(item) {
  return actressProfiles.value[item.id] || {}
}

function isBadProfileName(value) {
  const text = String(value || '').trim().toLowerCase()
  return !text || text.includes('404') || text.includes('页面未找到') || text.includes('page not found')
}

function actressName(item) {
  if (!item) return ''
  const profileName = actressProfile(item).name
  if (!isBadProfileName(profileName)) return profileName
  if (!isBadProfileName(item.name)) return item.name
  return item.id
}

function actressCover(item) {
  if (!item) return ''
  return item.cover || item.cover_url || item.avatar || item.image || item.photo || actressProfile(item).cover || item.latest_cover || ''
}

function actressCoverUrl(item) {
  const cover = actressCover(item)
  if (!cover) return ''
  if (isLatestWorkCover(item)) {
    return proxyImage(cover, { id: item.latest_av_id || item.id, cover }, { kind: 'cover', avId: item.latest_av_id || item.id })
  }
  return proxyImage(cover, null, { kind: 'actor', entityId: actorAssetId(item) })
}

function isLatestWorkCover(item) {
  const cover = actressCover(item)
  return !!cover && cover === item?.latest_cover
}

async function hydrateActressProfiles(items) {
  const missing = items
    .filter((item) => item?.id && !actressCover(item) && !actressProfiles.value[item.id])
    .slice(0, 12)

  if (!missing.length) return

  for (const item of missing) {
    try {
      const payload = await api(`/api/subscriptions/actress/${encodeURIComponent(item.id)}/profile`)
      const profile = payload.profile || {}
      if (profile.name || profile.cover) {
        actressProfiles.value = {
          ...actressProfiles.value,
          [item.id]: {
            name: isBadProfileName(profile.name) ? '' : (profile.name || ''),
            cover: profile.cover || ''
          }
        }
      }
    } catch {
      actressProfiles.value = {
        ...actressProfiles.value,
        [item.id]: { name: item.name || item.id, cover: '' }
      }
    }
  }
}

function actresses(item) {
  const raw = item.actresses || item.actress || []
  const list = Array.isArray(raw) ? raw : [raw]
  return list.flatMap((actor) => {
    if (typeof actor === 'string') return splitActorNames(actor).map((name) => ({ name, id: '' }))
    return { name: actor?.name || '', id: actor?.id || actor?.code || '' }
  }).filter((actor) => actor.name)
}

function splitActorNames(value) {
  const text = String(value || '').trim()
  if (!text) return []
  const parts = text.split(/\s*[、,|]\s*|\s{2,}/).map((item) => item.trim()).filter(Boolean)
  if (parts.length > 1) return parts
  const spaced = text.split(/\s+/).map((item) => item.trim()).filter(Boolean)
  if (spaced.length >= 2 && spaced.length <= 20 && spaced.every((item) => item.length >= 2 && item.length <= 16)) return spaced
  return [text]
}

function washMessage(item) {
  const wash = item.wash && typeof item.wash === 'object' ? item.wash : null
  if (!wash?.download_message) return ''
  return wash.download_message
}

function displayStatusNote(item) {
  if (item.standard_progress) return standardNote(item.standard_progress)
  if (item.standard_auto) return '自动订阅 · ' + (item.download_message || '等待匹配资源')
  const message = item?.download_message || washMessage(item) || ''
  if (!message) return ''
  if (String(message).includes('qBittorrent 已存在')) {
    return `${message}，等待后处理确认文件路径`
  }
  return message
}

function toggleActionMenu(id) {
  actionMenuId.value = actionMenuId.value === id ? '' : id
  actressMenuId.value = ''
}

function toggleActressMenu(id) {
  actressMenuId.value = actressMenuId.value === id ? '' : id
  actionMenuId.value = ''
}

function closeActionMenu() {
  actionMenuId.value = ''
  actressMenuId.value = ''
}

function openDetail(item) {
  closeActionMenu()
  detailItem.value = item
}

function openActress(item) {
  const id = item.id || item.code || ''
  const name = item.name || ''
  if (!id && !name) return
  const query = id ? { actress_id: id, actress_name: name } : { q: name, type: 'actress' }
  router.push({ path: '/subscription-search', query })
}

function openMaker(link) {
  if (!link?.url) return
  router.push({ path: '/makers', query: { url: link.url, name: link.name || '' } })
}

async function runBusy(id, action, success) {
  busyId.value = id
  notice.value = ''
  try {
    const response = await action()
    notice.value = response?.result?.message || success
    if (mainTab.value === 'av') await avQuery.refetch()
    else await actressQuery.refetch()
  } catch (error) {
    notice.value = error.message || '操作失败'
  } finally {
    busyId.value = ''
    closeActionMenu()
  }
}

function downloadAv(item) {
  runBusy(item.id, () => postJson(`/api/subscriptions/av/${encodeURIComponent(item.id)}/download`), `${item.id} 已执行下载检查`)
}

function standardDownload(item) {
  if (!window.confirm(`确认下载 ${item.id} 到 MovieMuse 标准库？将使用现有订阅过滤条件，保留原片做种，验收后切换 AV1。`)) return
  runBusy(item.id, () => postJson(`/api/subscriptions/av/${encodeURIComponent(item.id)}/standard-download`), `${item.id} 已提交标准库检查`)
}

function resumeStandard(item) {
  runBusy(item.id, () => postJson(resumeUrl(item.id, item.standard_task_id)), `${item.id} 已提交复查`)
}

function toggleAutomatic() {
  const enable = !trial.value.automatic
  if (enable && !window.confirm('将按原订阅条件自动查重、下载并入库，保留做种原片。确认开启？')) return
  runBusy('automatic', () => postJson('/api/subscriptions/standard/automatic?enabled=' + enable),
    enable ? '自动订阅已开启' : '已暂停新一轮自动下载，在途任务继续处理')
}

function setAvStatus(item, status) {
  runBusy(item.id, () => postJson(`/api/subscriptions/av/${encodeURIComponent(item.id)}/status`, { status }), `${item.id} 已重新加入订阅`)
}

function cancelWash(item) {
  const mode = washStatus(item) && item?.wash?.mode === '4k' ? '4k' : 'chinese'
  runBusy(item.id, () => postJson(`/api/subscriptions/av/${encodeURIComponent(item.id)}/wash`, { mode, status: 'cancelled' }), `${item.id} 已取消洗版`)
}

function requestWash(item, mode = 'chinese') {
  const label = mode === '4k' ? '4K 洗版' : '中文洗版'
  return runBusy(item.id, () => postJson(`/api/subscriptions/av/${encodeURIComponent(item.id)}/wash`, { mode, status: 'requested' }), `${item.id} 已加入${label}轮询`)
}

function openWashDialog(item) {
  closeActionMenu()
  washTarget.value = item
}

async function confirmWash(mode) {
  if (!washTarget.value) return
  const item = washTarget.value
  await requestWash(item, mode)
  washTarget.value = null
}

function removeAv(item) {
  runBusy(item.id, () => api(`/api/subscriptions/av/${encodeURIComponent(item.id)}`, { method: 'DELETE' }), `${item.id} 已取消订阅`)
}

async function recheckLibrary() {
  if (checkingLibrary.value) return
  const ids = failedChecks.value.map(item => item.id)
  checkingLibrary.value = true
  let found = 0
  let missing = 0
  try {
    for (const [index, id] of ids.entries()) {
      notice.value = `正在重新查重 ${index + 1}/${ids.length}，仅查询 Jellyfin，不发起下载`
      const result = await postJson(`/api/subscriptions/av/${encodeURIComponent(id)}/recheck-jellyfin`)
      if (result.status === 'found') found++
      if (result.status === 'not_found') missing++
    }
    notice.value = `查重完成，已入库 ${found} 部，未入库 ${missing} 部，跳过 ${ids.length - found - missing} 部。未发起下载。`
  } catch (error) {
    notice.value = `查重中止，已核对 ${found + missing} 部。${error.message || '请检查 Jellyfin 连接'}`
  } finally {
    await avQuery.refetch()
    checkingLibrary.value = false
  }
}

async function downloadPending() {
  downloadingPending.value = true
  notice.value = ''
  try {
    const result = await postJson('/api/subscriptions/av/download-pending')
    notice.value = `一键下载完成：发送 ${result.sent || 0}，未找到 ${result.not_found || 0}，失败 ${result.failed || 0}`
    await avQuery.refetch()
  } catch (error) {
    notice.value = error.message || '一键下载失败'
  } finally {
    downloadingPending.value = false
  }
}

async function cleanupDirtySubscriptions() {
  cleanupBusy.value = true
  notice.value = ''
  try {
    const preview = await postJson('/api/subscriptions/av/cleanup-dirty', { dry_run: true })
    const count = preview.result?.candidate_count || 0
    if (!count) {
      notice.value = '没有需要清理的历史脏订阅'
      return
    }
    const names = (preview.result?.candidates || []).slice(0, 5).map((item) => item.id).join(', ')
    const ok = window.confirm(`将清理 ${count} 条历史脏订阅${names ? `：${names}` : ''}。继续吗？`)
    if (!ok) return
    const result = await postJson('/api/subscriptions/av/cleanup-dirty', { dry_run: false })
    notice.value = `已清理 ${result.result?.removed_count || 0} 条历史脏订阅`
    await avQuery.refetch()
  } catch (error) {
    notice.value = error.message || '清理历史脏订阅失败'
  } finally {
    cleanupBusy.value = false
  }
}

function openConfig(item) {
  closeActionMenu()
  configActress.value = item
  actressForm.since_date = item.since_date || new Date().toISOString().slice(0, 10)
  actressForm.poll_enabled = item.poll_enabled !== false
  actressForm.include_vr = item.include_vr === true
}

function saveActressConfig() {
  if (!configActress.value) return
  const id = configActress.value.id
  runBusy(
    id,
    () => postJson(`/api/subscriptions/actress/${encodeURIComponent(id)}`, { ...actressForm }),
    `${configActress.value.name || id} 配置已保存`
  )
  configActress.value = null
}

function openSubscribeLatestDialog(item) {
  closeActionMenu()
  subscribeLatestTarget.value = item
  subscribeLatestForm.since_date = item.since_date || new Date().toISOString().slice(0, 10)
  subscribeLatestForm.include_vr = item.include_vr === true
}

async function confirmSubscribeLatest() {
  if (!subscribeLatestTarget.value) return
  const item = subscribeLatestTarget.value
  await runBusy(
    item.id,
    async () => {
      await postJson(`/api/subscriptions/actress/${encodeURIComponent(item.id)}`, {
        since_date: subscribeLatestForm.since_date,
        include_vr: subscribeLatestForm.include_vr,
        poll_enabled: item.poll_enabled !== false,
        name: actressName(item),
        cover: item.cover || item.cover_url || actressProfile(item).cover || '',
        latest_cover: item.latest_cover || '',
        latest_av_id: item.latest_av_id || '',
        latest_title: item.latest_title || '',
        latest_date: item.latest_date || ''
      })
      await postJson(`/api/subscriptions/actress/${encodeURIComponent(item.id)}/subscribe-latest`)
    },
    `${actressName(item)} 已执行一键订阅`
  )
  subscribeLatestTarget.value = null
}

function removeActress(item) {
  runBusy(item.id, () => api(`/api/subscriptions/actress/${encodeURIComponent(item.id)}`, { method: 'DELETE' }), `${item.name || item.id} 已取消订阅`)
}
</script>

<style scoped>
.subscriptions-view {
  min-width: 0;
  display: grid;
  gap: 24px;
}

.subscription-filter {
  box-sizing: border-box;
  width: min(100%, 320px);
  min-height: 38px;
  margin: 0 0 6px auto;
  padding: 0 12px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
}

.filter-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  color: var(--mm-muted);
}

.top-tabs,
.state-tabs {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  border-bottom: 1px solid var(--mm-border);
}

.top-tabs button,
.state-tabs button {
  min-height: 44px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--mm-muted);
  font-weight: 500;
  cursor: pointer;
}

.top-tabs button {
  padding: 0 24px;
  font-size: 18px;
}

.state-tabs button {
  padding: 0 18px;
  font-size: 15px;
}

.top-tabs button.active,
.state-tabs button.active {
  border-bottom-color: var(--mm-primary);
  color: var(--mm-primary);
}

.top-tabs span,
.state-tabs span {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  min-height: 22px;
  margin-left: 6px;
  border-radius: 9999px;
  background: var(--mm-surface);
  font-size: 12px;
}

.tab-panel {
  display: grid;
  gap: 18px;
}

.resident-status {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  color: var(--mm-muted);
  font-size: var(--mm-font-size-sm);
}
@media (max-width: 600px) {
  .state-tabs { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 4px; }
  .state-tabs button { display: grid; place-items: center; padding: 4px 0; font-size: 14px; }
  .state-tabs span { margin-left: 0; }
  .state-tabs .scope-filter { grid-column: 1 / -1; width: 100%; margin: 4px 0 8px; }
}
.scope-filter {
  margin-left: auto;
  align-self: center;
  border-radius: var(--mm-radius-sm);
  color: var(--mm-text);
  border: 1px solid var(--mm-border);
  background: var(--mm-control-bg);
  padding: 7px 9px;
}
.state-line {
  display: flex; align-items: center; flex-wrap: wrap; gap: 5px 8px; align-self: end;
  color: var(--mm-muted); font-size: var(--mm-font-size-sm);
}
.state-line strong { margin-left: auto; color: var(--mm-text); }
.state-line .wash-entry { margin-left:auto; color:var(--mm-primary); min-height:32px; padding:4px 13px; }
.candidate-link { color:var(--mm-primary); cursor:pointer; }
.state-line small { width: 100%; font-size: inherit; line-height: 1.45; overflow-wrap: anywhere; }
.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 270px), 1fr));
  gap: 16px;
}

.more-menu {
  position: relative;
}

.more-trigger {
  display: grid;
  grid-template-columns: repeat(3, 4px);
  gap: 3px;
  place-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  appearance: none;
  cursor: pointer;
  filter: drop-shadow(0 1px 4px rgba(0, 0, 0, .42));
}

.more-trigger span {
  width: 4px;
  height: 4px;
  border-radius: 999px;
  background: #fff;
}

.more-trigger:hover,
.more-trigger:focus-visible {
  background: transparent;
  outline: 2px solid rgba(255, 255, 255, .72);
  outline-offset: 2px;
}

.more-panel {
  position: absolute;
  top: 40px;
  right: 0;
  z-index: 8;
  display: grid;
  min-width: 150px;
  overflow: hidden;
  border: 1px solid var(--mm-border);
  border-radius: 12px;
  background: var(--mm-card-bg);
  box-shadow: var(--mm-menu-shadow);
}

.more-panel button {
  min-height: 38px;
  padding: 0 14px;
  border: 0;
  background: var(--mm-card-bg);
  color: var(--mm-text);
  font-size: var(--mm-font-size-sm);
  text-align: left;
  cursor: pointer;
}

.more-panel button:hover {
  background: var(--mm-primary-soft);
  color: var(--mm-primary);
}

.actress-card {
  position: relative;
  overflow: hidden;
  box-shadow: none;
}


.actress-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.actress-cover img.is-work-cover {
  padding: 10px;
  object-fit: contain;
  background: var(--mm-image-bg);
}

.actress-body p {
  margin: 0;
  color: var(--mm-muted);
  font-size: 13px;
}

.actress-body h3 {
  margin: 0;
  color: var(--mm-text);
  font-size: 15px;
  font-weight: 500;
  line-height: 1.45;
}

.actress-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 16px;
}

.actress-cover {
  display: grid;
  place-items: center;
  width: 100%;
  aspect-ratio: 1 / 1;
  border: 0;
  background: var(--mm-surface);
  color: var(--mm-muted);
  cursor: pointer;
}

.actress-body {
  display: grid;
  gap: 8px;
  padding: 14px;
}


.empty {
  padding: 24px;
  color: var(--mm-muted);
}

.modal-mask {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: grid;
  place-items: center;
  padding: 24px;
  background: rgba(34, 34, 34, .42);
}

.config-modal {
  position: relative;
  width: min(560px, 100%);
  padding: 28px;
}

.wash-modal {
  position: relative;
  display: grid;
  gap: 16px;
  width: min(460px, 100%);
  padding: 28px;
}

.wash-modal h2,
.wash-modal p {
  margin: 0;
}

.wash-modal h2 {
  color: var(--mm-text);
  font-size: 24px;
  font-weight: var(--mm-font-weight-semibold);
}

.wash-modal p {
  color: var(--mm-muted);
  line-height: 1.7;
}

.wash-actions {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 8px;
}

.config-modal h2 {
  margin: 0 0 20px;
  font-size: 24px;
  font-weight: 600;
}

.modal-hint {
  margin: -8px 0 18px;
  color: var(--mm-muted);
  line-height: 1.6;
}

.config-modal label {
  display: grid;
  gap: 8px;
  margin-bottom: 16px;
}

.config-modal input[type="date"] {
  min-height: 44px;
  padding: 0 12px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
}

.check-row {
  display: flex !important;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.check-row input {
  width: 22px;
  height: 22px;
}

.modal-close {
  position: absolute;
  top: 18px;
  right: 18px;
  border: 0;
  background: transparent;
  color: var(--mm-muted);
  font-size: 28px;
  cursor: pointer;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}
</style>


