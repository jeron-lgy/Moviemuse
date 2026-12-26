<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { Activity, Box, CircleAlert, CircleCheck, Copy, History, Monitor, RefreshCw, X } from '@lucide/vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import Overview from './Overview.vue'
import ActivityLog from './ActivityLog.vue'
import Maintenance from './Maintenance.vue'
import TaskDetails from './TaskDetails.vue'
import { useWorker } from './useWorker'
import { dateTime } from './presentation.mjs'
import logoUrl from './assets/moviemuse-worker-logo.png'

const worker = useWorker()
const status = computed(() => worker.status)
const nav = [
  { id: 'overview', label: '运行', icon: Activity },
  { id: 'activity', label: '任务记录', icon: History },
  { id: 'models', label: '模型与环境', icon: Box }
]
const route = ref(location.hash)
const path = computed(() => route.value.replace(/^#\//, '').split('/'))
const page = computed(() => nav.find(item => item.id === path.value[0])?.id || 'overview')
const selected = ref(null)
const current = computed(() => selected.value && (worker.jobs.find(j => j.id === selected.value.id) || selected.value))

function navigate() {
  route.value = location.hash
  selected.value = null
  window.scrollTo(0, 0)
}
onMounted(() => window.addEventListener('hashchange', navigate))
onBeforeUnmount(() => window.removeEventListener('hashchange', navigate))
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <div class="frame">
        <a class="wordmark" href="#/overview"><img :src="logoUrl" alt=""><strong>MovieMuse</strong><span>Worker</span></a>
        <nav aria-label="主导航">
          <a v-for="item in nav" :key="item.id" :href="'#/' + item.id" :aria-current="page === item.id ? 'page' : undefined">
            <component :is="item.icon" :size="16"/>{{ item.label }}
          </a>
        </nav>
        <a class="host" href="#/models/device" :title="status?.hostname || '本机设备'">
          <Monitor :size="16"/><span class="clip">{{ status?.hostname || '本机设备' }}</span>
        </a>
      </div>
    </header>

    <main class="frame">
      <div v-if="!worker.connected" class="disconnected" role="status">
        <CircleAlert v-if="worker.error" class="warning" :size="30"/>
        <RefreshCw v-else class="spin" :size="26"/>
        <h1>{{ worker.error ? '无法连接本机服务' : '正在连接本机服务' }}</h1>
        <p v-if="worker.error">{{ worker.error }} · 正在自动重连</p>
        <p v-if="status">上次更新 {{ dateTime(status.updated_at) }}</p>
        <BaseButton v-if="worker.error" @click="worker.refresh"><RefreshCw/>重新连接</BaseButton>
      </div>
      <Overview v-else-if="page === 'overview'" :worker="worker" @select="selected = $event"/>
      <ActivityLog v-else-if="page === 'activity'" :worker="worker" :initial-filter="path[1]" @select="selected = $event"/>
      <Maintenance v-else :worker="worker" :section="path[1]"/>
    </main>

    <footer>
      <div class="frame">
        <span v-if="worker.connected"><CircleCheck class="success"/>本机服务正常</span>
        <span v-else>{{ worker.error ? '本机服务连接异常' : '连接中' }}</span>
        <a v-if="worker.connected" href="#/models/device">
          {{ status.pairing?.paired ? '已配对' : '未配对' }} · {{ status.controller_synced_at ? '配置已同步' : '配置未同步' }}
        </a>
        <button v-if="status?.worker_id" class="link device-id" :title="'复制设备 ID · ' + status.worker_id" @click="worker.copy(status.worker_id, '设备 ID 已复制')">
          设备 ID　{{ status.worker_id.slice(0, 8) }}<Copy :size="13"/>
        </button>
      </div>
    </footer>
    <TaskDetails v-if="current && worker.connected" :job="current" :worker="worker" @close="selected = null"/>
    <button v-if="worker.notice && !current" class="toast" role="status" @click="worker.notice = ''">{{ worker.notice }}<X :size="16"/></button>
  </div>
</template>
