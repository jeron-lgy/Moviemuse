<template>
  <section class="makers-view" @click="closeMenus">
    <PageHeader
      kicker="订阅管理"
      :title="activeMaker?.name || '厂牌发售'"
      description="首屏读取厂牌最近 14 条作品，JavDB 与 DMM/FANZA 统一走本地缓存。"
    >
      <template #actions>
        <BaseButton variant="primary" type="button" :disabled="loading" @click="refreshCurrent">
          {{ loading ? '刷新中' : '刷新当前厂牌' }}
        </BaseButton>
      </template>
    </PageHeader>

    <BaseCard class="maker-toolbar">
      <div class="maker-tabs">
        <button
          v-for="maker in makers"
          :key="maker.url"
          :class="{ active: maker.url === activeUrl }"
          type="button"
          @click="selectMaker(maker)"
        >
          {{ maker.name }}
        </button>
        <button class="add-maker" type="button" @click="showMakerDialog = true">+</button>
      </div>
      <form class="maker-search" @submit.prevent="searchByUrl">
        <input
          v-model.trim="manualUrl"
          type="url"
          placeholder="厂牌：JavDB 链接，例如 https://javdb.com/makers/7R?f=download"
        >
        <BaseButton type="submit" :disabled="!manualUrl">读取</BaseButton>
      </form>
      <p aria-live="polite">
        {{ cacheStatus }}
        <span v-if="cacheMeta.fetched_at"> · {{ new Date(cacheMeta.fetched_at * 1000).toLocaleString() }}</span>
        <span v-if="cacheMeta.strategy"> · JavLibrary {{ sourceInfo('javlibrary') }} · DMM {{ sourceInfo('dmm') }} · JavDB {{ sourceInfo('javdb') }}</span>
        <span v-else> · {{ activeMaker?.preferred_listing_source === 'javlibrary' ? 'JavLibrary 优先，DMM 补全' : '按厂牌首选源查询' }}</span>
        <span v-if="cacheMeta.retained"> · 保留历史 {{ cacheMeta.retained }} 条</span>
      </p>
    </BaseCard>

    <NoticeBanner v-if="errorMessage" tone="error">{{ errorMessage }}</NoticeBanner>
    <NoticeBanner v-else-if="successMessage">{{ successMessage }}</NoticeBanner>

    <section class="result-section">
      <div class="section-head">
        <h2>最近发售</h2>
        <span>{{ movies.length }} 条</span>
      </div>
      <BaseCard as="div" class="empty" v-if="loading && !movies.length">正在读取厂牌发售...</BaseCard>
      <BaseCard as="div" class="empty" v-else-if="!movies.length">该厂牌暂时没有作品数据。</BaseCard>
      <div v-else class="card-grid">
        <SubscriptionMovieCard
          @dismiss="closeMenus"
          v-for="item in movies"
          :key="item.url || item.id"
          :item="item"
          :cover-url="proxyImage(item.cover, item)"
          :show-actors="false"
          variant="compact"
          poster-fit="contain"
          @detail="openDetail"
        >
          <template v-if="isMovieSubscribed(item)" #menu>
            <div class="more-menu" @click.stop>
              <button class="more-trigger" type="button" aria-label="更多操作" @click.stop="toggleMovieMenu(item)">
                <span></span><span></span><span></span>
              </button>
              <div v-if="movieMenuId === movieKey(item)" class="more-panel" @click.stop>
                <button type="button" @click="openSubscribe(item, true)">重新订阅</button>
              </div>
            </div>
          </template>
          <template #actions>
            <BaseButton type="button" @click.stop="openDetail(item)">详情</BaseButton>
            <SubscriptionHoverButton
              v-if="isMovieSubscriptionCancelable(item)"
              :busy="busyMovie === movieKey(item)"
              @click.stop="cancelMovieSubscription(item)"
            />
            <BaseButton v-else variant="primary" type="button" :disabled="isMovieSubscribed(item)" @click.stop="openSubscribe(item)">
              {{ movieSubscribeLabel(item) }}
            </BaseButton>
          </template>
        </SubscriptionMovieCard>
      </div>
      <div v-if="!loading && hasMore" class="load-more">
        <BaseButton type="button" :disabled="loadingMore" @click="loadMore">
          {{ loadingMore ? '加载中...' : '加载更多' }}
        </BaseButton>
      </div>
    </section>

    <SubscribeAvDialog
      v-if="subscribeItem"
      :preview="avQuery.data.value?.subscription_preview === true"
      :trial-available="avQuery.data.value?.single_trial?.phase === 'armed' && !isMovieSubscribed(subscribeItem)"
      :item="subscribeItem"
      :cover-url="proxyImage(subscribeItem.cover, subscribeItem)"
      :submitting="submitting"
      @close="closeSubscribe"
      @confirm="confirmSubscribe"
    />

    <MovieDetailDialog
      v-if="detailItem"
      :item="detailItem"
      @close="detailItem = null"
      @subscribe-av="openSubscribe"
      @actor="openActress"
      @maker="openMakerFromDetail"
      @recommend="openDetail"
    />

    <div v-if="showMakerDialog" class="modal-mask" @click.self="showMakerDialog = false">
      <BaseCard as="form" class="maker-dialog" @submit.prevent="addMaker">
        <button class="modal-close" type="button" @click="showMakerDialog = false">x</button>
        <h2>添加常驻厂牌</h2>
        <label>
          厂牌名称
          <input v-model.trim="newMaker.name" placeholder="例如 S1 NO.1 STYLE">
        </label>
        <label>
          JavDB 链接
          <input v-model.trim="newMaker.url" type="url" placeholder="https://javdb.com/makers/7R?f=download">
        </label>
        <label>
          发售首选源
          <select v-model="newMaker.preferred_listing_source">
            <option value="javlibrary">JavLibrary</option>
            <option value="dmm">DMM/FANZA</option>
            <option value="javdb">JavDB</option>
            <option value="auto">自动</option>
          </select>
        </label>
        <div class="modal-actions">
          <BaseButton type="button" @click="showMakerDialog = false">取消</BaseButton>
          <BaseButton variant="primary" type="submit" :disabled="savingMaker || !newMaker.name || !newMaker.url">
            {{ savingMaker ? '保存中' : '保存' }}
          </BaseButton>
        </div>
      </BaseCard>
    </div>
  </section>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { useRoute, useRouter } from 'vue-router'
import MovieDetailDialog from '../components/MovieDetailDialog.vue'
import SubscribeAvDialog from '../components/SubscribeAvDialog.vue'
import SubscriptionHoverButton from '../components/SubscriptionHoverButton.vue'
import SubscriptionMovieCard from '../components/SubscriptionMovieCard.vue'
import { api, postJson } from '../lib/api'
import { imageProxyUrl } from '../lib/images'
import { avSubscribeLabel, normalizeAvId, subscribedAv } from '../lib/subscriptionStatus'

const route = useRoute()
const router = useRouter()
const queryClient = useQueryClient()

const defaultMakers = [
  { name: 'S1 NO.1 STYLE', url: 'https://javdb.com/makers/7R?f=download', preferred_listing_source: 'javlibrary' },
  { name: 'PRESTIGE', url: 'https://javdb.com/makers/6M?f=download', preferred_listing_source: 'javlibrary' },
  { name: 'IDEA POCKET', url: 'https://javdb.com/makers/ZXX?f=download', preferred_listing_source: 'javlibrary' },
  { name: 'Madonna', url: 'https://javdb.com/makers/zKW?f=download', preferred_listing_source: 'javlibrary' },
  { name: 'SOD Create', url: 'https://javdb.com/makers/q6?f=download', preferred_listing_source: 'javlibrary' }
]

const { data: settingsData, refetch: refetchSettings, isFetched: settingsReady } = useQuery({
  queryKey: ['subscription-settings'],
  queryFn: () => api('/api/subscriptions/settings'),
  staleTime: 60_000
})

const avQuery = useQuery({
  queryKey: ['subscriptions', 'av'],
  queryFn: () => api('/api/subscriptions/av'),
  staleTime: 300_000,
  refetchInterval: false
})

const activeUrl = ref('')
const manualUrl = ref('')
const movies = ref([])
const loading = ref(false)
const loadingMore = ref(false)
const listingLimit = ref(14)
const hasMore = ref(false)
const listingMemoryCache = new Map()
let requestId = 0
let displayedUrl = ''
const cacheMeta = ref({})
const cacheStatus = computed(() => {
  const meta = cacheMeta.value
  if (meta.storage_failed) return '已获取列表，写入缓存失败'
  if (meta.failed) return '刷新失败，保留已有列表'
  if (meta.refresh) return '正在更新，暂时显示上次列表'
  if (meta.partial) return '部分页面未能更新，显示可用条目'
  return meta.cached ? '本地缓存' : '最近发售'
})
function sourceInfo(name) {
  const hints = { stale: '沿用旧缓存', empty: '无结果', error: '读取失败', partial: '部分失败', skipped: '未使用', disabled: '已关闭' }
  const hint = hints[cacheMeta.value[name + '_status']]
  const count = cacheMeta.value[name] || 0
  return hint ? (count ? count + ' 条（' + hint + '）' : hint) : count + ' 条'
}
const errorMessage = ref('')
const successMessage = ref('')
const subscribeItem = ref(null)
const detailItem = ref(null)
const submitting = ref(false)
const movieMenuId = ref('')
const busyMovie = ref('')
const showMakerDialog = ref(false)
const savingMaker = ref(false)
const newMaker = reactive({ name: '', url: '', preferred_listing_source: 'javlibrary' })
const LISTING_CACHE_PREFIX = 'moviemuse:maker-listing:'

const makers = computed(() => {
  const rows = settingsData.value?.settings?.pinned_makers
  return Array.isArray(rows) && rows.length ? rows : defaultMakers
})
const activeMaker = computed(() => makers.value.find((maker) => maker.url === activeUrl.value) || makers.value[0])
const avSubscriptions = computed(() => Array.isArray(avQuery.data.value?.subscriptions) ? avQuery.data.value.subscriptions : [])

watch([() => route.query.url, settingsReady], ([, ready]) => {
  if (ready) applyRouteMaker()
}, { immediate: true })

function selectMaker(maker) {
  activeUrl.value = maker.url
  manualUrl.value = maker.url
  listingLimit.value = 14
  if (String(route.query.url || '') === maker.url) {
    loadListing()
  } else {
    router.replace({ path: '/makers', query: { url: maker.url, name: maker.name } })
  }
}

function searchByUrl() {
  activeUrl.value = manualUrl.value
  listingLimit.value = 14
  loadListing()
}

function refreshCurrent() {
  loadListing(true)
}

function loadMore() {
  listingLimit.value = Math.min(60, listingLimit.value + 14)
  loadListing(false, true)
}

function applyRouteMaker() {
  const url = String(route.query.url || '')
  if (url) {
    activeUrl.value = url
    manualUrl.value = url
  } else if (!activeUrl.value) {
    activeUrl.value = makers.value[0]?.url || defaultMakers[0].url
    manualUrl.value = activeUrl.value
  }
  listingLimit.value = 14
  loadListing()
}

async function loadListing(force = false, keepContent = false) {
  const url = activeUrl.value || manualUrl.value
  if (!url) return
  const sequence = ++requestId
  const limit = listingLimit.value
  const maker = activeMaker.value
  const key = [url, maker?.name, maker?.preferred_listing_source, limit].join('|')
  if (displayedUrl !== url) {
    displayedUrl = url
    movies.value = []
    hasMore.value = false
    cacheMeta.value = {}
  }
  // A session snapshot is only for immediate paint. Always check the server
  // for a newer scheduled result, even in a long-lived browser tab.
  if (!force && !keepContent) {
    const cached = listingMemoryCache.get(key) || readListingCache(key)
    if (cached && Date.now() - cached.cachedAt < 300000) {
      movies.value = cached.movies
      cacheMeta.value = { ...cached.meta, cached: true }
      hasMore.value = cached.hasMore
    }
  }
  loading.value = !keepContent
  loadingMore.value = keepContent
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const params = new URLSearchParams({ url, limit: String(Math.min(60, limit + 1)) })
    if (maker?.name) params.set('name', maker.name)
    if (force) params.set('force', 'true')
    else if (!keepContent) params.set('prefer_cache', 'true')
    for (let attempt = 0; attempt < 2; attempt++) {
      const payload = await api('/api/javdb/listing?' + params)
      if (sequence !== requestId) return
      const results = Array.isArray(payload.results) ? payload.results : []
      cacheMeta.value = payload.cache || {}
      hasMore.value = limit < 60 && (results.length > limit || !!cacheMeta.value.more)
      movies.value = results.slice(0, limit)
      if (!cacheMeta.value.refresh) break
      params.delete('prefer_cache')
    }
    if (!cacheMeta.value.failed && !cacheMeta.value.storage_failed && movies.value.length) {
      const cached = { movies: movies.value, hasMore: hasMore.value, cachedAt: Date.now(), meta: cacheMeta.value }
      listingMemoryCache.set(key, cached)
      try { sessionStorage.setItem(LISTING_CACHE_PREFIX + key, JSON.stringify(cached)) } catch { /* quota */ }
    }
  } catch (error) {
    if (sequence !== requestId) return
    if (keepContent) listingLimit.value = Math.max(14, Math.ceil(movies.value.length / 14) * 14)
    cacheMeta.value = { ...cacheMeta.value, refresh: false, failed: !!movies.value.length }
    errorMessage.value = error.message || '读取厂牌发售失败'
  } finally {
    if (sequence === requestId) {
      loadingMore.value = false
      loading.value = false
    }
  }
}

function readListingCache(key) {
  try {
    const value = JSON.parse(sessionStorage.getItem(LISTING_CACHE_PREFIX + key) || 'null')
    return Array.isArray(value?.movies) && Number.isFinite(value.cachedAt) ? value : null
  } catch {
    return null
  }
}

function proxyImage(url, item = null) {
  return imageProxyUrl(url, item)
}

function openDetail(item) {
  detailItem.value = item
}

function openActress(actor) {
  if (!actor?.name && !actor?.id) return
  detailItem.value = null
  router.push({ path: '/subscription-search', query: { type: 'actress', q: actor.name || actor.id } })
}

function openMakerFromDetail(link) {
  if (!link?.url) return
  detailItem.value = null
  activeUrl.value = link.url
  manualUrl.value = link.url
  listingLimit.value = 14
  if (String(route.query.url || '') === link.url) {
    loadListing()
  } else {
    router.replace({ path: '/makers', query: { url: link.url, name: link.name || '' } })
  }
}

function movieKey(item) {
  return normalizeAvId(item?.id || item?.code || '') || String(item?.url || '')
}

function isMovieSubscribed(item) {
  return !!subscribedAv(item, avSubscriptions.value)
}

function movieSubscribeLabel(item) {
  return avSubscribeLabel(item, avSubscriptions.value)
}

function isMovieSubscriptionCancelable(item) {
  return movieSubscribeLabel(item) === '已订阅'
}

function openSubscribe(item, force = false) {
  if (!force && isMovieSubscribed(item)) return
  closeMenus()
  subscribeItem.value = item
}

function closeSubscribe() {
  subscribeItem.value = null
}

function toggleMovieMenu(item) {
  const key = movieKey(item)
  movieMenuId.value = movieMenuId.value === key ? '' : key
}

function closeMenus() {
  movieMenuId.value = ''
}

async function confirmSubscribe(filters, live = false) {
  if (!subscribeItem.value) return
  submitting.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const payload = await postJson('/api/subscriptions/av', {
      ...subscribeItem.value,
      single_trial: live,
      filters: { ...filters },
      subscription_mode: filters.subscription_mode
    })
    updateSubscriptionCache(payload.subscription)
    await avQuery.refetch()
    successMessage.value = live ? '已提交下载，可在订阅页查看进度。' :
      `${subscribeItem.value.id} 已加入订阅${avQuery.data.value?.subscription_preview ? '，仅预览，未发起下载' : ''}`
    subscribeItem.value = null
  } catch (error) {
    errorMessage.value = error.message || '订阅失败'
  } finally {
    submitting.value = false
  }
}

async function cancelMovieSubscription(item) {
  const current = subscribedAv(item, avSubscriptions.value)
  const id = current?.id || item?.id
  const key = movieKey(item)
  if (!id || busyMovie.value) return
  busyMovie.value = key
  errorMessage.value = ''
  successMessage.value = ''
  try {
    await api(`/api/subscriptions/av/${encodeURIComponent(id)}`, { method: 'DELETE' })
    removeSubscriptionCacheItem(id)
    await avQuery.refetch()
    successMessage.value = `${id} 已取消订阅`
  } catch (error) {
    errorMessage.value = error.message || '取消订阅失败'
  } finally {
    busyMovie.value = ''
  }
}

function updateSubscriptionCache(item) {
  if (!item?.id) return
  const key = ['subscriptions', 'av']
  queryClient.setQueryData(key, (current) => {
    const rows = Array.isArray(current?.subscriptions) ? current.subscriptions : []
    return {
      ...(current || {}),
      subscriptions: [item, ...rows.filter((row) => row?.id !== item.id)]
    }
  })
  queryClient.invalidateQueries({ queryKey: key })
}

function removeSubscriptionCacheItem(id) {
  if (!id) return
  const key = ['subscriptions', 'av']
  queryClient.setQueryData(key, (current) => {
    const rows = Array.isArray(current?.subscriptions) ? current.subscriptions : []
    return {
      ...(current || {}),
      subscriptions: rows.filter((row) => row?.id !== id)
    }
  })
  queryClient.invalidateQueries({ queryKey: key })
}

async function addMaker() {
  savingMaker.value = true
  errorMessage.value = ''
  successMessage.value = ''
  try {
    const next = [
      ...makers.value.filter((maker) => maker.url !== newMaker.url),
      { name: newMaker.name, url: newMaker.url, preferred_listing_source: newMaker.preferred_listing_source || 'javlibrary' }
    ]
    await postJson('/api/subscriptions/settings', { pinned_makers: next })
    await refetchSettings()
    activeUrl.value = newMaker.url
    manualUrl.value = newMaker.url
    newMaker.name = ''
    newMaker.url = ''
    newMaker.preferred_listing_source = 'javlibrary'
    showMakerDialog.value = false
    successMessage.value = '常驻厂牌已保存'
    await loadListing()
  } catch (error) {
    errorMessage.value = error.message || '保存厂牌失败'
  } finally {
    savingMaker.value = false
  }
}
</script>

<style scoped>
.makers-view {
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
h3,
p {
  margin: 0;
}

h1 {
  color: var(--mm-text);
  font-size: 30px;
  font-weight: 650;
  letter-spacing: 0;
}

.maker-toolbar p {
  margin-top: 8px;
  color: var(--mm-muted);
  line-height: 1.7;
}

.maker-toolbar {
  display: grid;
  gap: 16px;
  padding: 18px;
}

.maker-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.maker-tabs button {
  min-height: 42px;
  padding: 0 18px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-muted);
  font-weight: 600;
  cursor: pointer;
}

.maker-tabs button.active {
  border-color: var(--mm-primary);
  background: var(--mm-primary-soft);
  color: var(--mm-primary);
}

.maker-tabs .add-maker {
  width: 48px;
  padding: 0;
  color: var(--mm-primary);
  font-size: 24px;
}

.maker-search {
  display: none;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 12px;
}

.maker-search input,
.maker-dialog input {
  min-height: 44px;
  width: 100%;
  padding: 0 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}

.section-head h2 {
  font-size: 22px;
  font-weight: 600;
}

.section-head span {
  color: var(--mm-muted);
}

.card-grid {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 16px;
}

.load-more {
  display: flex;
  justify-content: center;
  margin-top: 22px;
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

.more-panel {
  position: absolute;
  top: 40px;
  right: 0;
  z-index: 10;
  min-width: 124px;
  padding: 6px;
  border: 1px solid var(--mm-border);
  border-radius: var(--mm-radius-sm);
  background: var(--mm-card-bg);
  box-shadow: var(--mm-shadow-md);
}

.more-panel button {
  width: 100%;
  min-height: 34px;
  border: 0;
  border-radius: var(--mm-radius-sm);
  background: transparent;
  color: var(--mm-text);
  font-weight: 600;
  cursor: pointer;
}

.more-panel button:hover {
  background: var(--mm-primary-soft);
  color: var(--mm-primary);
}

.empty {
  padding: 48px;
  color: var(--mm-muted);
  text-align: center;
}

.modal-mask {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: grid;
  place-items: center;
  padding: 24px;
  background: rgba(34, 34, 34, .45);
}

.maker-dialog {
  position: relative;
  width: min(560px, 100%);
  max-height: min(86vh, 900px);
  display: grid;
  gap: 18px;
  overflow: auto;
  padding: 28px;
}

.maker-dialog label {
  display: grid;
  gap: 8px;
  color: var(--mm-text);
  font-weight: 600;
}

.modal-close {
  position: absolute;
  top: 14px;
  right: 14px;
  border: 0;
  background: transparent;
  color: var(--mm-muted);
  font-size: 24px;
  cursor: pointer;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 24px;
}

@media (max-width: 1500px) {
  .card-grid {
    grid-template-columns: repeat(5, minmax(0, 1fr));
  }
}

@media (max-width: 1100px) {
  .card-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 760px) {
  .maker-search {
    grid-template-columns: 1fr;
  }

  .card-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
