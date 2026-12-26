<script setup>
import { computed, onBeforeUnmount, onMounted } from 'vue'
import { Download, ExternalLink, FolderOpen, HardDrive, Pause, Play, RefreshCw, Trash2, X } from '@lucide/vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import BaseCard from '../../src/components/ui/BaseCard.vue'
import { bytes, dateTime, duration, percent } from './presentation.mjs'

const props = defineProps({ worker: Object })
// Only enumerate local model files while this page is visible.
let poll
async function refreshModels() {
  await props.worker.loadModels()
  if (poll !== null) poll = setTimeout(refreshModels, 4000)
}
onMounted(refreshModels)
onBeforeUnmount(() => {
  clearTimeout(poll)
  poll = null
})
const data = computed(() => props.worker.models)
const storage = computed(() => data.value?.storage)
const advice = computed(() => data.value?.recommendation || props.worker.status.model_recommendation || {})
const locked = computed(() => props.worker.busy.modelAction || props.worker.busy.download || !!props.worker.modelError)
const versions = {
  not_installed: '—', not_checked: '未检查', local_version_unknown: '本地版本未知',
  up_to_date: '已是最新', update_available: '有可用更新', check_failed: '检查失败'
}
const states = {
  queued: '等待下载', downloading: '下载中', pausing: '正在暂停', paused: '已暂停', cancelling: '正在取消', failed: '下载失败'
}
// Downloads are newest first. A successful retry supersedes earlier failed attempts.
const downloads = computed(() => {
  const jobs = new Map()
  for (const job of data.value?.downloads || []) {
    if (!jobs.has(job.model_id)) jobs.set(job.model_id, job)
  }
  return [...jobs.values()].filter(job => states[job.state])
})
const models = computed(() => (data.value?.models || []).map(model => {
  const job = downloads.value.find(item => item.model_id === model.id)
  const label = job ? states[job.state] : !model.installed ? '未安装' : model.verified ? '已验证' : '需要修复'
  const needsUpdate = model.installed && model.version_status === 'update_available'
  return { ...model, job, labelText: label, needsUpdate }
}))
const revision = value => value?.slice(0, 8) || '—'
</script>

<template>
  <div class="stack">
    <div v-if="worker.modelError" class="callout warning" role="alert">模型列表刷新失败，正在重试。{{ worker.modelError }}</div>
    <p v-else-if="!data">正在读取本机模型…</p>
    <template v-if="data">
      <div class="row-title storage">
        <span :title="advice.reason">显卡推荐　<b>{{ advice.recommended_label || '—' }}</b></span>
        <span v-if="storage" :title="storage.path"><HardDrive :size="16"/> 磁盘已用 {{ bytes(storage.used_bytes) }} / {{ bytes(storage.total_bytes) }} · 可用 {{ bytes(storage.free_bytes) }}</span>
      </div>
      <BaseCard v-for="job in downloads" :key="job.id" padding="sm" class="download">
        <div class="row-title">
          <h2>{{ job.model_id }} · {{ states[job.state] }} <span v-if="job.state !== 'failed'">{{ percent(job.progress) }}</span></h2>
          <div class="actions">
            <a class="link" href="https://huggingface.co/docs/huggingface_hub/guides/download" target="_blank" rel="noreferrer">手动安装指引<ExternalLink/></a>
            <BaseButton size="sm" v-if="job.state === 'failed'" :disabled="locked" @click="worker.downloadAction(job, 'resume')"><RefreshCw/>重试</BaseButton>
            <BaseButton size="sm" v-else :disabled="locked || !['paused', 'downloading'].includes(job.state)" @click="worker.downloadAction(job, job.state === 'paused' ? 'resume' : 'pause')">
              <component :is="job.state === 'paused' ? Play : Pause"/>{{ job.state === 'paused' ? '继续' : '暂停' }}
            </BaseButton>
            <BaseButton size="sm" :disabled="locked || job.state === 'cancelling'" @click="worker.downloadAction(job, 'cancel')">
              <X/>{{ job.state === 'failed' ? '清理临时文件' : '取消' }}
            </BaseButton>
          </div>
        </div>
        <p class="failed" v-if="job.state === 'failed'">{{ job.error || '下载没有完成' }}</p>
        <template v-else>
          <div class="meter"><i :style="{ width: percent(job.progress) }"/></div>
          <small>{{ bytes(job.downloaded_bytes) }} / {{ bytes(job.total_bytes) }} · {{ job.current_file || (job.files_completed || 0) + ' / ' + (job.files_total || 0) + ' 个文件' }}
            <template v-if="job.speed_bytes_per_second"> · {{ bytes(job.speed_bytes_per_second) }}/s</template>
            <template v-if="job.eta_seconds"> · 剩余约 {{ duration(job.eta_seconds) }}</template>
          </small>
        </template>
      </BaseCard>

      <BaseCard padding="none" class="model-table">
        <div class="model-row labels"><span>模型名称</span><span>本机状态</span><span>大小</span><span>版本</span><span>操作</span></div>
        <div v-for="model in models" :key="model.id" class="model-row">
          <div><b>{{ model.label }}</b><small v-if="model.active" class="info">控制端指定</small><small v-else-if="advice.recommended_model === model.id">显卡推荐</small></div>
          <div :title="model.modified_at ? '修改时间 ' + dateTime(model.modified_at) : ''">
            <span :class="model.job ? (model.job.state === 'failed' ? 'failed' : 'info') : model.verified ? 'success' : model.installed ? 'warning' : ''">{{ model.labelText }}</span>
            <small v-if="model.job && model.installed">{{ model.verified ? '本机已验证' : '本机未验证' }}</small>
          </div>
          <span>{{ bytes(model.actual_size_bytes || model.size_bytes, 2) }}</span>
          <div :title="model.version_error">
            <span :class="{ warning: model.needsUpdate }">{{ versions[model.version_status] || '未检查' }}</span>
            <small v-if="model.installed">{{ revision(model.local_revision) }}<template v-if="model.needsUpdate"> → {{ revision(model.latest_revision) }}</template></small>
            <small v-if="model.active && model.installed && (!model.verified || model.needsUpdate)">请先在控制端切换模型</small>
          </div>
          <div class="actions">
            <template v-if="!model.job">
              <BaseButton size="sm" v-if="!model.installed || (!model.verified && !model.active)" :disabled="locked" @click="worker.modelAction(model, 'download')">
                <Download/>{{ model.installed ? '修复模型' : '下载模型' }}
              </BaseButton>
              <BaseButton size="sm" v-else-if="model.needsUpdate && !model.active" :disabled="locked" @click="worker.modelAction(model, 'update')">更新</BaseButton>
              <BaseButton size="sm" v-if="model.installed && !model.verified" :disabled="locked" @click="worker.modelAction(model, 'verify')">验证</BaseButton>
            </template>
            <BaseButton size="sm" variant="ghost" :disabled="locked" title="打开文件夹" :aria-label="'打开 ' + model.label + ' 文件夹'" @click="worker.modelAction(model, 'open-folder')"><FolderOpen/></BaseButton>
            <BaseButton size="sm" variant="ghost" v-if="model.installed && !model.active && !model.job" :disabled="locked" title="删除本机模型" :aria-label="'删除 ' + model.label" @click="worker.modelAction(model, 'remove')"><Trash2/></BaseButton>
          </div>
        </div>
      </BaseCard>
      <p class="caption">{{ advice.reason }}　下载完成后，请在 MovieMuse 控制端选择要使用的模型。</p>
    </template>
  </div>
</template>
