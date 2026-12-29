<script setup>
import { computed, ref } from 'vue'
import { AudioLines, ChevronRight, Copy, Film, Languages } from '@lucide/vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import BaseCard from '../../src/components/ui/BaseCard.vue'
import { dateTime, elapsed } from './presentation.mjs'

const props = defineProps({ worker: Object, initialFilter: String })
defineEmits(['select'])
const filters = {
  all: '全部', running: '运行中', waiting: '排队中', completed: '已完成',
  unconfirmed: '待核对', archived: '已归档', failed: '失败', cancelled: '已取消'
}
const icons = { transcode: Film, whisper: AudioLines, translation: Languages }
const type = ref('all')
const review = computed(() => props.worker.status.history_review)
const filter = computed(() => Object.hasOwn(filters, props.initialFilter) ? props.initialFilter : 'all')
const jobs = computed(() => props.worker.jobs.filter(j => type.value === 'all' || j.type === type.value))
const visible = computed(() => jobs.value.filter(j => filter.value === 'all' || j.group === filter.value))
const counts = computed(() => {
  const result = { all: jobs.value.length }
  for (const job of jobs.value) result[job.group] = (result[job.group] || 0) + 1
  return result
})
</script>

<template>
  <section>
    <div class="heading">
      <div class="log-title">
        <h1>任务记录</h1>
        <small v-if="worker.status.counts">本机近 24 小时　完成 {{ worker.status.counts.completed_today }} 项 · 失败 {{ worker.status.counts.failed_today }} 项</small>
      </div>
      <BaseButton :disabled="worker.busy.diagnostics" @click="worker.diagnostics"><Copy/>复制诊断</BaseButton>
    </div>
    <p v-if="review" aria-live="polite">{{ review.automatic ? '空闲时自动核对' : '历史成品核对中' }} · 已核对 {{ review.done }} / {{ review.total }} · 当前文件 {{ Math.floor(review.progress * 100) }}%</p>
    <p v-else-if="filter === 'archived'">仅关闭了历史提醒。可在控制端的「任务中心 → 文件与存储」中撤销归档。</p>
    <p v-else-if="counts.unconfirmed && ['all', 'unconfirmed'].includes(filter)">历史回执不会触发重新转码。可在控制端的「任务中心 → 文件与存储」中单独核对或归档。</p>
    <div class="toolbar">
      <div class="filters">
        <a v-for="(label, key) in filters" :key="key" :href="'#/activity/' + key" :aria-current="filter === key ? 'true' : undefined">
          {{ label }} <span>{{ counts[key] || 0 }}</span>
        </a>
      </div>
      <select v-model="type" aria-label="任务类型">
        <option value="all">全部类型</option><option value="transcode">转码与验收</option>
        <option value="whisper">字幕识别</option><option value="translation">翻译</option>
      </select>
    </div>
    <BaseCard padding="none" class="activity-table">
      <div class="activity-row labels">
        <span>文件</span><span>类型</span><span>状态</span><span>进度</span><span>耗时</span><span>更新时间</span>
      </div>
      <button v-for="job in visible" :key="job.id" class="activity-row" @click="$emit('select', job)">
        <span class="filename"><component :is="icons[job.type] || Film" :size="17"/><b class="clip" :title="job.name">{{ job.name }}</b></span>
        <span>{{ job.type_label }}</span>
        <span :class="job.group">{{ job.label }}</span>
        <span>{{ job.progressText || '—' }}</span>
        <span>{{ elapsed(job, worker.status.updated_at) }}</span>
        <span class="timestamp">{{ dateTime(job.updated_at) }}</span><ChevronRight :size="15"/>
      </button>
      <div v-if="!visible.length" class="empty">暂无符合条件的任务</div>
    </BaseCard>
    <p class="caption">仅显示本机执行记录。任务调度、重试和入库进度请在 MovieMuse 控制端查看。</p>
  </section>
</template>
