<template>
  <TaskDialog title="文件与存储" @close="close">
    <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
    <NoticeBanner v-if="message">{{ message }}</NoticeBanner>
    <p v-if="!report && pending">正在读取存储状态…</p>
    <template v-if="report">
      <PublicationReview v-if="report.history_review" :key="report.worker_id" :report="report" />
      <section v-if="report.standard_maintenance" class="storage">
        <h3>标准库工作副本</h3>
        <p>查看保留策略、待交接回执和可释放空间。做种源和播放目录始终保留。</p>
        <BaseButton type="button" :disabled="pending" @click="copies = true">工作副本与回执</BaseButton>
      </section>
      <section class="storage">
        <h3>{{ report.remote ? '接收端' : '本机' }}转码任务库 · {{ databaseLabel }}</h3>
        <p v-if="report.database.backup_count != null">转码库快照 {{ report.database.backup_count }} 份<span v-if="report.database.restored_from"> · 最近恢复自 {{ report.database.restored_from }}</span></p>
        <p v-if="report.controller_database" :class="{ warn: !report.controller_database.backup_ok }">
          控制端订阅与任务库快照 {{ report.controller_database.backup_count }} 份
          <span v-if="report.controller_database.latest_at"> · 最近备份 {{ new Date(report.controller_database.latest_at * 1000).toLocaleString() }}</span>
          <span v-if="!report.controller_database.backup_ok"> · 备份失败，请检查空间和目录权限</span>
        </p>
        <p v-if="report.warning" class="warn">{{ report.warning }}</p>
        <p v-if="report.database.quarantine">已隔离异常数据库 {{ report.database.quarantine }}。历史记录可能不完整，请核对现有成品。</p>
        <p v-if="report.database.bad_rows">跳过了 {{ report.database.bad_rows }} 条损坏的任务记录。</p>
        <p v-if="report.database.write_failed || report.database.backup_ok === false" class="warn">任务记录或备份写入失败，请检查磁盘空间与目录权限。</p>
        <div v-for="(disk, index) in report.volumes" :key="index" class="row">
          <div><strong>{{ index ? '媒体目录' : '任务数据' }}</strong><p>{{ disk.path }}</p></div>
          <span :class="{ warn: disk.status !== 'ok' }">
            <span v-if="disk.reserved_bytes">任务预留 {{ size(disk.reserved_bytes) }} · </span>
            {{ disk.status === 'unavailable' ? '无法读取' : '剩余 ' + size(disk.free_bytes) }} · 最低保留 {{ size(disk.reserve_bytes) }}
          </span>
        </div>
      </section>
      <section v-for="group in groups" :key="group.kind" class="storage">
        <h3>{{ group.title }} · {{ group.rows.length }} {{ group.kind === 'temporary' ? ' / ' + size(report.temporary_bytes) : '' }}</h3>
        <p>{{ group.note }}</p>
        <div v-for="row in group.rows" :key="reviewKey(row)" class="row">
          <div>
            <strong>{{ row.av_id || row.task_id || row.id }} · {{ row.scope === 'controller' ? '控制端' : '执行端' }}</strong>
            <p>{{ row.path }}</p>
            <p v-if="row.worker_id || row.id">设备 {{ row.worker_id?.slice(0, 8) || '未知' }} · 执行 {{ row.id?.slice(0, 8) || '未知' }}</p>
            <p v-if="row.changed" class="warn">标记保留后文件已变化，请重新核对。</p>
            <p v-else-if="row.scope === 'controller'">{{ row.has_digest ? '可核对发布摘要' : '无发布摘要，仅可校验视频质量' }}</p>
            <p>{{ stateLabel(row) }} · {{ row.finished_at ? new Date(row.finished_at * 1000).toLocaleString() : '时间未知' }}</p>
            <p v-if="row.kind === 'output' && checks[reviewKey(row)]">{{ checks[reviewKey(row)] }}</p>
          </div>
          <div v-if="row.file.stamp && !row.busy" class="actions">
            <BaseButton v-if="row.kind === 'temporary' && row.can_clean" variant="danger" :disabled="pending" @click="act(row, 'clean')">清理</BaseButton>
            <template v-if="row.kind === 'output'">
              <BaseButton :disabled="pending" @click="act(row, 'verify')">只读校验</BaseButton>
              <BaseButton v-if="!row.temporary || row.temporary.state === 'missing'" :disabled="pending" @click="act(row, 'keep')">标记保留</BaseButton>
            </template>
          </div>
        </div>
      </section>
    </template>
    <template #actions>
      <BaseButton :disabled="pending" @click="load">刷新</BaseButton>
      <BaseButton variant="primary" :disabled="pending" @click="close">关闭</BaseButton>
    </template>
  </TaskDialog>
  <MaintenanceReview v-if="copies" copies @close="copies = false" @refresh="load" />
</template>

<script setup>
import { computed, defineAsyncComponent, onMounted, ref } from 'vue'
import { api, postJson } from '../lib/api'
import { storageRequest, storageRows } from '../lib/storageActions.mjs'
import TaskDialog from './TaskDialog.vue'
import PublicationReview from './PublicationReview.vue'

const emit = defineEmits(['close'])
const MaintenanceReview = defineAsyncComponent(() => import('./MaintenanceReview.vue'))
const copies = ref(false)
const report = ref(null)
const pending = ref(false)
const error = ref('')
const message = ref('')
const checks = ref({})
const endpoint = '/api/postprocess/storage'
const databaseLabel = computed(() => ({
  ok: '正常', restored: '已从快照恢复', rebuilt: '已重建', unavailable: '暂不可用'
})[report.value?.database?.status] || '未知')
const groups = computed(() => {
  const rows = storageRows(report.value || {})
  return [
    { kind: 'temporary', title: '异常临时文件', note: '仅列出已登记的转码残留。正在使用或无法确认归属的文件不可清理。' },
    { kind: 'output', title: '待核对成品', note: '重试或删除任务后仍可核对。只读校验不会入库，标记保留后文件仍在原处。' }
  ].map(group => ({ ...group, rows: rows.filter(row => row.kind === group.kind) }))
})

function reviewKey(row) {
  return [row.scope, row.artifact_id, row.id, row.kind, row.file.stamp].join('/')
}

function size(bytes) {
  if (bytes == null) return '未知'
  return bytes >= 1073741824 ? (bytes / 1073741824).toFixed(2) + ' GiB' : (bytes / 1048576).toFixed(2) + ' MiB'
}

function stateLabel(row) {
  if (row.busy) return '任务仍在执行'
  if (row.file.state !== 'present') return ({ missing: '文件暂不可见', outside: '超出授权目录', unsafe: '特殊文件，已保护' })[row.file.state] || '无法读取'
  return size(row.file.size) + (row.kind === 'temporary' && !row.can_clean ? ' · 需人工核对' : '')
}

function close() {
  if (!pending.value) emit('close')
}

async function load() {
  pending.value = true
  error.value = message.value = ''
  checks.value = {}
  try { report.value = await api(endpoint) }
  catch (e) { error.value = e.message }
  finally { pending.value = false }
}

async function act(row, action) {
  if (pending.value) return
  const payload = storageRequest(row, action, report.value.remote, text => window.confirm(text))
  if (!payload) return
  pending.value = true
  error.value = message.value = ''
  try {
    const result = await postJson(endpoint, payload)
    if (action === 'verify') {
      checks.value[reviewKey(row)] = result.ok
        ? `校验通过 · ${result.codec_name} · ${result.width} × ${result.height} · ${Math.round(result.duration)} 秒`
        : result.reason || '未通过校验'
    } else {
      if (result.status !== (action === 'clean' ? 'cleaned' : 'kept')) throw new Error('操作未确认，请刷新核对。')
      message.value = action === 'clean' ? '已清理临时文件。' : '已标记保留，文件未变动。'
      report.value = await api(endpoint)
    }
  } catch (e) { error.value = e.message }
  finally { pending.value = false }
}

onMounted(load)
</script>

<style scoped>
.storage { min-width: 0; padding: 16px; border: 1px solid var(--mm-border); border-radius: var(--mm-radius-md); }
.storage h3 { margin: 0 0 6px; font-weight: 650; }
.storage p { margin: 4px 0; font-size: 13px; color: var(--mm-muted); overflow-wrap: anywhere; }
.row, .actions { display: flex; align-items: center; gap: 10px; }
.row { justify-content: space-between; border-top: 1px solid var(--mm-border); margin-top: 12px; padding-top: 12px; font-size: 14px; }
.row > div:first-child { min-width: 0; overflow-wrap: anywhere; }
.row span, .actions { flex-shrink: 0; }
.storage .warn { color: var(--mm-danger); }
@media (max-width: 720px) { .row { align-items: flex-start; flex-direction: column; } }
</style>
