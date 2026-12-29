<script setup>
import { computed } from 'vue'
import {
  ArrowRight, AudioLines, ChevronRight, CircleAlert, Clock3, Film, Inbox, Languages,
  Pause, Play, RefreshCw, ShieldCheck, Thermometer
} from '@lucide/vue'
import BaseCard from '../../src/components/ui/BaseCard.vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import PairingCode from './PairingCode.vue'
import { dateTime, elapsed, guidance, overviewState, percent } from './presentation.mjs'

const props = defineProps({ worker: Object })
defineEmits(['select'])
const status = computed(() => props.worker.status)
const health = computed(() => props.worker.health)
const view = computed(() => overviewState(status.value, props.worker.jobs, health.value))
const showCode = computed(() => view.value.pairing && !view.value.busy)
const issue = computed(() => health.value.checking ? null : health.value.issue)
const recent = computed(() => props.worker.jobs
  .filter(job => job.group !== 'running' && job.group !== 'waiting')
  .slice(0, view.value.busy ? 2 : 3))
const icons = { transcode: Film, whisper: AudioLines, translation: Languages }
const gpus = computed(() => status.value.hardware?.gpus || [])
const gb = value => Number((value / 1024).toFixed(1))
</script>

<template>
  <section class="overview">
    <div class="heading">
      <div class="summary" aria-live="polite">
        <h1><i class="dot" :class="view.tone"/>{{ view.title }}</h1>
        <p>{{ view.note }}</p>
      </div>
      <BaseButton :disabled="worker.busy.toggle" :class="{ resume: view.paused }"
        :title="view.paused ? '允许接收新任务，暂停期间到期的副本需另行确认' : '暂停接单、工作副本交接与清理，已接收的任务继续处理'" @click="worker.toggle">
        <component :is="worker.busy.toggle ? RefreshCw : view.paused ? Play : Pause" :class="{ spin: worker.busy.toggle }"/>
        {{ view.paused ? '恢复接单' : '暂停接单' }}
      </BaseButton>
    </div>
    <div class="columns">
      <BaseCard class="work">
        <PairingCode v-if="showCode" :worker="worker"/>
        <div v-else-if="!view.busy && issue" class="issue-guide">
          <h2><CircleAlert :size="19" class="warning"/>{{ issue.summary }}</h2>
          <p v-if="issue.detail">{{ issue.detail }}</p>
          <p>{{ guidance(issue) }}</p>
          <a class="mm-button" href="#/models/environment">查看体检结果<ArrowRight/></a>
        </div>
        <template v-else>
          <div class="row-title">
            <h2>{{ view.busy ? '当前任务' : '最近任务' }}</h2>
            <a class="link" href="#/activity">全部记录<ChevronRight/></a>
          </div>
          <button v-for="job in view.running" :key="job.id" class="job" :class="job.type" @click="$emit('select', job)">
            <span class="job-icon"><component :is="icons[job.type] || Film" :size="17"/></span>
            <span class="job-body">
              <b class="clip" :title="job.name">{{ job.name }}</b>
              <small class="clip" :title="job.message">
                {{ job.type_label }}
                <template v-if="job.status === 'cancelling'"> · 正在取消</template>
                <template v-else-if="job.message"> · {{ job.message }}</template>
              </small>
            </span>
            <span class="job-stats">
              <strong>{{ job.progressText }}</strong>
              <small v-if="job.started_at">已用 {{ elapsed(job, status.updated_at) }}</small>
            </span>
            <span class="meter"><i :style="{ width: job.progressText }"/></span>
          </button>
          <a v-if="view.waiting.length" class="queue" href="#/activity/waiting">
            <Clock3 :size="15"/>排队中 · {{ view.waiting.length }} 项
            <span class="clip" :title="view.waiting[0].name">{{ view.waiting[0].name }}</span><ChevronRight :size="15"/>
          </a>
          <template v-if="!view.busy">
            <button v-for="job in recent" :key="job.id" class="recent" @click="$emit('select', job)">
              <component :is="icons[job.type] || Film" :size="18"/>
              <span class="job-body"><b class="clip" :title="job.name">{{ job.name }}</b>
                <small>{{ job.type_label }} · <span :class="job.group">{{ job.label }}</span></small>
              </span>
              <small>{{ dateTime(job.finished_at || job.updated_at) }}</small>
            </button>
            <div v-if="!recent.length" class="empty"><Inbox :size="30"/>暂无本机任务记录</div>
          </template>
        </template>
      </BaseCard>
      <BaseCard as="aside" class="resources">
        <div class="row-title">
          <h2>本机资源</h2>
          <span v-if="gpus.length === 1 && gpus[0].temperature_c" class="therm"><Thermometer :size="16"/>{{ gpus[0].temperature_c }} °C</span>
        </div>
        <div v-for="(gpu, index) in gpus" :key="index" class="gpu">
          <b>{{ gpu.name }}<template v-if="gpus.length > 1 && gpu.temperature_c"> · {{ gpu.temperature_c }} °C</template></b>
          <div class="metric"><span>GPU</span><b>{{ percent(gpu.utilization_percent) }}</b></div>
          <div class="meter"><i :style="{ width: percent(gpu.utilization_percent) }"/></div>
          <div class="metric"><span>显存</span><b>{{ gpu.memory_total_mb ? gb(gpu.memory_used_mb) + ' / ' + gb(gpu.memory_total_mb) + ' GB' : '—' }}</b></div>
          <div class="meter"><i :style="{ width: percent(gpu.memory_total_mb ? gpu.memory_used_mb / gpu.memory_total_mb * 100 : 0) }"/></div>
        </div>
        <div v-if="!gpus.length" class="no-gpu">
          <p>未检测到 NVIDIA GPU</p>
          <div class="metric" v-if="status.hardware?.cpu_usage_percent != null"><span>CPU</span><b>{{ percent(status.hardware.cpu_usage_percent) }}</b></div>
          <div class="metric" v-if="status.hardware?.memory?.used_percent != null"><span>内存</span><b>{{ percent(status.hardware.memory.used_percent) }}</b></div>
        </div>
        <a class="model-link" href="#/models"><small>控制端指定模型</small><b>{{ status.controller_synced_at ? status.effective_config?.model || '—' : '尚未同步' }}</b></a>
        <a class="health link" :class="health.healthy ? 'success' : health.checking ? 'info' : 'warning'" href="#/models/environment">
          <component :is="health.checking ? RefreshCw : health.healthy ? ShieldCheck : CircleAlert" :class="{ spin: health.checking }"/>
          {{ health.label }}<ChevronRight/>
        </a>
      </BaseCard>
    </div>
    <a v-if="view.busy && issue" class="callout" href="#/models/environment">
      <CircleAlert class="warning"/><span>{{ issue.label }}　{{ issue.detail || issue.summary }}</span>
      <b>查看处理方法<ArrowRight/></b>
    </a>
    <section v-else-if="view.busy && view.running.length <= 2 && recent.length" class="history-preview">
      <div class="row-title">
        <h2>最近记录</h2>
        <small v-if="status.counts">近 24 小时　完成 {{ status.counts.completed_today }} 项 · 失败 {{ status.counts.failed_today }} 项</small>
      </div>
      <button v-for="job in recent" :key="job.id" class="history-line" @click="$emit('select', job)">
        <component :is="icons[job.type] || Film" :size="15"/>
        <span class="clip" :title="job.name">{{ job.name }}</span>
        <span>{{ job.type_label }}</span>
        <span :class="job.group">{{ job.label }}</span>
        <time>{{ dateTime(job.finished_at || job.updated_at) }}</time>
        <ChevronRight :size="14"/>
      </button>
    </section>
  </section>
</template>
