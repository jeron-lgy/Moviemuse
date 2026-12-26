<template>
  <div class="modal-mask" @click.self="$emit('close')">
    <BaseCard as="form" class="subscribe-modal" @submit.prevent="submit">
      <button class="modal-close" type="button" @click="$emit('close')">×</button>
      <div class="modal-title-row">
        <img v-if="coverUrl" :src="coverUrl" alt="">
        <div>
          <h2>订阅 {{ item.id || item.code || '' }}</h2>
          <p>{{ item.title || item.name || item.id }}</p>
        </div>
      </div>
      <label v-for="field in filterFields" :key="field.key" class="check-row">
        <span>{{ field.label }}</span>
        <input v-model="filters[field.key]" type="checkbox">
      </label>
      <div class="size-row">
        <FormField label="最小体积(MB)">
          <input v-model="filters.min_size_mb" type="number" min="0">
        </FormField>
        <FormField label="最大体积(MB)">
          <input v-model="filters.max_size_mb" type="number" min="0">
        </FormField>
      </div>
      <div class="mode-group">
        <span>订阅模式</span>
        <label><input v-model="filters.subscription_mode" type="radio" value="strict"> 严格模式</label>
        <label><input v-model="filters.subscription_mode" type="radio" value="predownload"> 预下载模式</label>
      </div>
      <p v-if="trialAvailable && trialNote" class="trial-note" role="status">{{ trialNote }}</p>
      <label v-else-if="trialAvailable" class="check-row trial-check">
        <span>下载并入库 · 自动转码和生成字幕，保留原片做种。</span>
        <input v-model="live" type="checkbox">
      </label>
      <p v-if="trialAvailable && live && strategy && !trialNote" class="strategy-note">
        <strong>{{ strategy }}</strong> · {{ strategyHint }}
      </p>
      <div class="modal-actions">
        <BaseButton type="button" @click="$emit('close')">取消</BaseButton>
        <BaseButton variant="primary" type="submit" :disabled="submitting || checking">
          {{ submitting ? '处理中' : checking ? '查重中' : live && trialAvailable ? '确认下载并入库' : preview ? '仅订阅，不下载' : '确认' }}
        </BaseButton>
      </div>
    </BaseCard>
  </div>
</template>

<script setup>
import { reactive, ref, watch } from 'vue'
import { api } from '../lib/api'

const props = defineProps({
  trialAvailable: Boolean,
  preview: Boolean,
  item: {
    type: Object,
    required: true
  },
  coverUrl: {
    type: String,
    default: ''
  },
  submitting: {
    type: Boolean,
    default: false
  }
})

const emit = defineEmits(['close', 'confirm'])

const filterFields = [
  { key: 'only_chinese', label: '仅中文' },
  { key: 'only_uncensored', label: '仅无码' },
  { key: 'exclude_uncensored', label: '排除无码' },
  { key: 'only_free', label: '仅免费' },
  { key: 'only_uhd', label: '仅 UHD' },
  { key: 'exclude_uhd', label: '排除 UHD' }
]

const filters = reactive(defaultFilters())
const live = ref(false)
const checking = ref(false)
const trialNote = ref('')
const strategy = ref('')
const strategyHint = ref('')

watch(
  () => [props.trialAvailable, props.item.id || props.item.code],
  async ([available, id], _, onCleanup) => {
    live.value = false
    checking.value = Boolean(available)
    trialNote.value = ''
    strategy.value = ''
    if (!available) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    trialNote.value = '正在向 Jellyfin 核对入库状态…'
    try {
      const result = await api(`/api/subscriptions/av/trial-preflight?av_id=${encodeURIComponent(id || '')}`, {
        signal: controller.signal
      })
      if (controller.signal.aborted) return
      trialNote.value = result.in_library ? 'Jellyfin 已有这部影片，将跳过下载。' : ''
      live.value = Boolean(result.resident && !result.in_library)
      strategy.value = result.release_strategy || ''
      const order = (result.release_order || []).join(' → ')
      strategyHint.value = (result.resolution_first ? '先比较清晰度，再比较版本。' : '') + order
        + (result.watch_future ? '。此新订阅将自动追踪更优版本，验收通过后切换播放文件。' : '')
    } catch (error) {
      if (!controller.signal.aborted) trialNote.value = error.message || '暂时无法查重，暂停实测。'
    } finally {
      if (!controller.signal.aborted) checking.value = false
    }
  },
  { immediate: true }
)

watch(
  () => props.item,
  () => {
    live.value = false
    Object.assign(filters, defaultFilters())
  },
  { immediate: true }
)

function defaultFilters() {
  return {
    only_chinese: false,
    only_uncensored: false,
    exclude_uncensored: false,
    only_free: false,
    only_uhd: false,
    exclude_uhd: false,
    min_size_mb: '',
    max_size_mb: '',
    subscription_mode: 'strict'
  }
}

function submit() {
  if (checking.value || props.submitting) return
  emit('confirm', { ...filters }, props.trialAvailable && !trialNote.value && live.value)
}
</script>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  z-index: 80;
  display: grid;
  place-items: center;
  padding: 24px;
  background: rgba(34, 34, 34, .42);
}

.subscribe-modal {
  position: relative;
  max-height: calc(100dvh - 48px);
  overflow-y: auto;
  width: min(760px, 100%);
  padding: 28px;
}

.trial-note,
.trial-check {
  color: var(--mm-primary);
  line-height: 1.5;
  gap: 16px;
}

.trial-check input {
  flex-shrink: 0;
}

.modal-close {
  position: absolute;
  top: 16px;
  right: 18px;
  border: 0;
  background: transparent;
  color: var(--mm-muted);
  font-size: 28px;
  cursor: pointer;
}

.modal-title-row {
  display: grid;
  grid-template-columns: 104px minmax(0, 1fr);
  gap: 18px;
  align-items: start;
  margin-bottom: 20px;
  padding-right: 34px;
}

.modal-title-row img {
  width: 104px;
  aspect-ratio: 2 / 3;
  border-radius: var(--mm-radius-sm);
  object-fit: cover;
}

.modal-title-row h2,
.modal-title-row p {
  margin: 0;
}

.modal-title-row h2 {
  font-size: var(--mm-font-size-section);
  font-weight: var(--mm-font-weight-semibold);
}

.modal-title-row p {
  margin-top: 8px;
  color: var(--mm-muted);
  line-height: 1.6;
}

.check-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
  min-height: 44px;
  font-weight: var(--mm-font-weight-semibold);
}

.check-row input,
.mode-group input {
  width: 22px;
  height: 22px;
  accent-color: var(--mm-primary);
}

.size-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-top: 16px;
}

.mode-group {
  display: grid;
  gap: 12px;
  margin-top: 18px;
}

.mode-group > span {
  font-weight: var(--mm-font-weight-semibold);
}

.mode-group label {
  display: flex;
  align-items: center;
  gap: 10px;
}

.strategy-note {
  margin: 4px 0 0;
  color: var(--mm-muted);
  line-height: 1.6;
}

.strategy-note strong {
  color: var(--mm-primary);
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 28px;
}

@media (max-width: 720px) {
  .modal-title-row,
  .size-row {
    grid-template-columns: 1fr;
  }
}
</style>
