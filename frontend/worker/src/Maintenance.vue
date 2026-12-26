<script setup>
import { computed } from 'vue'
import { CircleAlert, CircleCheck, Copy, Cpu, Download, ExternalLink, RefreshCw } from '@lucide/vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import BaseCard from '../../src/components/ui/BaseCard.vue'
import BaseTabs from '../../src/components/ui/BaseTabs.vue'
import PairingCode from './PairingCode.vue'
import ModelLibrary from './ModelLibrary.vue'
import { bytes, dateTime, duration, guidance } from './presentation.mjs'

const props = defineProps({ worker: Object, section: String })
const tabs = [
  { label: 'Whisper 模型', value: 'library' },
  { label: '环境体检', value: 'environment' },
  { label: '设备与更新', value: 'device' }
]
const tab = computed(() => tabs.find(t => t.value === props.section)?.value || 'library')
function changeTab(value) {
  location.hash = value === 'library' ? '/models' : '/models/' + value
}

const status = computed(() => props.worker.status)
const health = computed(() => props.worker.health)
const runtime = computed(() => status.value.gpu_runtime || {})
const software = computed(() => status.value.software_update || {})
const versionText = computed(() => ({
  not_checked: '尚未检查', unpublished: '渠道暂无发布版本', development: '开发版本',
  up_to_date: '已是最新版本', update_available: '可更新至 ' + software.value.latest_version,
  check_failed: '检查失败'
})[software.value.version_status] || '尚未检查')
const runtimeText = computed(() => {
  const gpu = runtime.value
  const source = { local: '本机安装', bundled: '安装包内置', system: 'Windows 系统', mixed: '混合来源' }
  switch (gpu.status) {
    case 'ready': return 'CUDA 12 / cuDNN 9 可用 · ' + (source[gpu.source] || '已安装')
    case 'installing': return (gpu.job?.message || '正在安装') + ' · 请勿关闭窗口'
    case 'installed_restart_required': return '已安装，请重新打开 MovieMuse Worker 使其生效'
    case 'failed': return gpu.job?.error || '安装失败，请检查网络后重试'
    default: return 'Whisper GPU 识别需要安装运行库，安装后占用约 ' + bytes(gpu.estimated_installed_bytes || 1826900000)
  }
})
</script>

<template>
  <section class="maintenance">
    <div class="heading">
      <h1>模型与环境</h1>
      <BaseTabs :tabs="tabs" :model-value="tab" @update:model-value="changeTab"/>
      <BaseButton v-if="tab === 'environment'" :disabled="health.checking" @click="worker.scan()">
        <RefreshCw :class="{ spin: health.checking }"/>{{ health.checking ? '体检中' : '重新体检' }}
      </BaseButton>
      <BaseButton v-else-if="tab === 'device'" :disabled="worker.busy.software" @click="worker.checkVersions('software')">
        <RefreshCw :class="{ spin: worker.busy.software }"/>检查客户端更新
      </BaseButton>
      <BaseButton v-else :disabled="worker.busy.models" @click="worker.checkVersions('models')">
        <RefreshCw :class="{ spin: worker.busy.models }"/>检查模型更新
      </BaseButton>
    </div>
    <ModelLibrary v-if="tab === 'library'" :worker="worker"/>
    <div v-else-if="tab === 'environment'" class="stack">
      <BaseCard v-if="health.issue && !health.checking" class="issue row-title" padding="sm">
        <div><b class="warning">{{ health.issue.summary }}</b><p>{{ guidance(health.issue) }}</p></div>
        <a v-if="health.issue.id === 'model'" class="mm-button" href="#/models">查看模型</a>
        <a v-else-if="health.issue.action === 'controller'" class="mm-button" href="#/models/device">查看配对</a>
      </BaseCard>
      <BaseCard class="row-title runtime" padding="sm">
        <Cpu :size="22"/>
        <div><h2>NVIDIA 运行环境</h2><p>{{ runtimeText }}</p></div>
        <BaseButton v-if="['missing','failed'].includes(runtime.status)" :disabled="!runtime.installable || worker.busy.install" @click="worker.install">
          <Download/>{{ runtime.status === 'failed' ? '重新安装' : '安装运行环境' }}
        </BaseButton>
        <CircleCheck v-else-if="runtime.status === 'ready'" class="success"/>
      </BaseCard>
      <BaseCard>
        <div class="row-title"><h2>{{ health.label }}</h2><small>上次检测　{{ dateTime(status.readiness?.checked_at) }}</small></div>
        <div class="checks">
          <div v-for="item in health.checks" :key="item.id">
            <CircleCheck v-if="item.status === 'pass'" class="success" :size="17"/>
            <CircleAlert v-else :class="item.status === 'fail' ? 'failed' : 'warning'" :size="17"/>
            <div><b>{{ item.label }}</b><p>{{ item.summary }}</p><p v-if="item.detail">{{ item.detail }}</p></div>
          </div>
        </div>
      </BaseCard>
    </div>
    <div v-else class="columns">
      <BaseCard>
        <div class="row-title"><h2>{{ status.hostname }}</h2>
          <BaseButton size="sm" :disabled="worker.busy.diagnostics" @click="worker.diagnostics"><Copy/>复制诊断</BaseButton>
        </div>
        <dl>
          <dt>设备 ID</dt><dd>{{ status.worker_id || '—' }}</dd>
          <dt>服务已运行</dt><dd>{{ duration(status.uptime_seconds) }}</dd>
          <dt>控制端配对</dt><dd>{{ status.pairing?.paired ? '已配对' : '未配对' }}</dd>
          <dt>配置同步</dt><dd>{{ dateTime(status.controller_synced_at) }}</dd>
          <dt>接单开关</dt><dd>{{ status.compute_enabled === false ? '已暂停' : '已开启' }}</dd>
        </dl>
        <details v-if="status.pairing?.paired"><summary>重新配对</summary><PairingCode :worker="worker"/></details>
        <PairingCode v-else :worker="worker"/>
      </BaseCard>
      <BaseCard>
        <h2>MovieMuse Worker</h2>
        <dl>
          <dt>当前版本</dt><dd>{{ status.build_version || 'dev' }}</dd>
          <dt>构建提交</dt><dd :title="status.build_revision">{{ status.build_revision?.slice(0, 8) || '本地' }}</dd>
          <dt>更新渠道</dt><dd>{{ software.channel === 'beta' ? 'Beta' : '正式版' }}</dd>
          <dt>版本状态</dt><dd :class="{ warning: software.update_available }">{{ versionText }}</dd>
          <dt>上次检查</dt><dd>{{ dateTime(software.checked_at) }}</dd>
        </dl>
        <p v-if="software.error" class="failed">{{ software.error }}</p>
        <a v-if="software.update_available && software.release_url?.startsWith('https://')" class="link" :href="software.release_url" target="_blank" rel="noreferrer">
          前往发布页<ExternalLink/>
        </a>
      </BaseCard>
    </div>
  </section>
</template>
