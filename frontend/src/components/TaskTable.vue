<template>
  <div class="task-table managed">
    <div class="task-row head">
      <span></span>
      <span>#</span>
      <span>番号 / 任务</span>
      <span>阶段</span>
      <span>路径</span>
      <span>进度</span>
      <span>状态</span>
      <span>操作</span>
    </div>
    <article v-for="job in jobs" :key="job.id" class="task-row">
      <input class="select-cell" :disabled="busy" :checked="isSelected(job.id)" type="checkbox" @change="$emit('toggle', job.id)">
      <span class="id-cell" :title="taskId(job)">{{ taskId(job) }}</span>
      <div class="title-cell">
        <strong>{{ job.title }}</strong>
        <em>{{ job.modelLabel }} · {{ job.createdLabel }}</em>
      </div>
      <span class="phase-cell mm-pill">{{ job.phaseLabel }}</span>
      <div class="path-cell">
        <p :title="job.path">{{ job.path }}</p>
        <em v-if="job.progressDetail" class="progress-detail" :title="job.progressDetail" :class="{ failure: job.statusKey === 'failed' || job.raw?.error_code }">{{ job.progressDetail }}</em>
      </div>
      <div class="progress-cell">
        <span v-if="!job.stages || job.showProgress" :class="['progress-track', job.progressTone || job.statusKey]">
          <i :style="{ width: `${progressWidth(job)}%` }"></i>
        </span>
        <span v-else class="waiting-note">等待阶段回执</span>
        <strong v-if="job.showProgress || job.progressLabel">{{ job.progressLabel || `${progressWidth(job)}%` }}</strong>
      </div>
      <span :class="['status-pill', job.statusKey]">{{ job.statusLabel }}</span>
      <div class="action-cell">
        <button v-if="job.canRetry" type="button" :disabled="busy" @click="$emit('retry', job)">
          {{ pendingId === job.id ? '提交中' : job.retryLabel || '重试' }}
        </button>
        <button v-else-if="job.raw?.standard_resume" type="button" :disabled="busy" @click="$emit('resume', job)">
          {{ pendingId === job.id ? '核对中' : '重新核对' }}
        </button>
        <button v-else-if="job.canRun" type="button" :disabled="busy" @click="$emit('run', job)">{{ pendingId === job.id ? '提交中' : '运行' }}</button>
        <button v-else-if="job.cancelReviewJobId" type="button" :disabled="busy" @click="$emit('confirm-stopped', job)">
          {{ pendingId === job.id ? '核对中' : '核对停止' }}
        </button>
        <button v-else-if="job.canCancelTranscode" type="button" :disabled="busy" @click="$emit('cancel', job)">
          {{ pendingId === job.id ? '取消中' : job.raw.status === 'cancel_pending' ? '重试取消' : '取消转码' }}
        </button>
        <button v-else-if="job.repairingSubtitle" type="button" :disabled="busy" @click="$emit('cancel', job)">
          {{ pendingId === job.id ? '取消中' : '取消补做' }}
        </button>
        <span v-else>—</span>
      </div>
      <small v-if="job.raw?.standard_progress?.metadata_missing?.length" class="metadata-note">
        上次检查待补 · {{ job.raw.standard_progress.metadata_missing.join('、') }}，不影响视频处理
      </small>
      <LibraryStages v-if="job.stages" class="stage-line" :stages="job.stages" :active="job.currentStage" />
    </article>
  </div>
</template>

<script setup>
import LibraryStages from './LibraryStages.vue'
const props = defineProps({
  jobs: {
    type: Array,
    default: () => []
  },
  selectedIds: {
    type: Object,
    default: () => new Set()
  },
  busy: Boolean,
  pendingId: String
})

defineEmits(['toggle', 'retry', 'run', 'resume', 'cancel', 'confirm-stopped'])

function isSelected(id) {
  return typeof props.selectedIds?.has === 'function' && props.selectedIds.has(id)
}

function taskId(job) {
  return String(job.rawId || job.fileId || '-')
}

function progressWidth(job) {
  if (job.statusKey === 'completed') return 100
  return Math.max(0, Math.min(100, Number(job.progressPercent || 0)))
}
</script>

<style scoped>
.metadata-note { grid-column: 1 / -1; color: var(--mm-muted); }
.task-table {
  overflow: auto;
  border: 1px solid var(--mm-border);
  border-radius: var(--mm-radius-md);
}

.task-row {
  display: grid;
  grid-template-columns: 32px minmax(230px, .56fr) minmax(220px, .82fr) 96px minmax(360px, 1.25fr) minmax(280px, .86fr) 160px 126px;
  gap: 14px;
  align-items: center;
  min-width: 1450px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--mm-border);
}

.task-table.managed { container: managed-table / inline-size; }
.managed .task-row {
  grid-template-columns: 22px minmax(72px, .65fr) minmax(125px, 1fr) 90px minmax(180px, 2.2fr) minmax(110px, 1fr) 116px 98px;
  min-width: 940px;
  column-gap: 12px;
}
.managed .task-row .id-cell { overflow: hidden; text-overflow: ellipsis; }
.managed .progress-cell { grid-template-columns: minmax(0, 1fr) 40px; }
.managed .progress-track.running i, .managed .progress-track.translating i { background: var(--mm-primary); }
.managed .progress-track.completed i { background: var(--mm-success); }
.waiting-note { grid-column: 1 / -1; color: var(--mm-muted); font-size: var(--mm-font-size-sm); }
.stage-line { grid-column: 3 / -1; }
.managed .progress-detail { white-space: normal; overflow-wrap: anywhere; }
@container managed-table (max-width: 939px) {
  .managed .task-row.head { display: none; }
  .managed .task-row {
    min-width: 0;
    grid-template-columns: 22px minmax(100px, 1fr) minmax(120px, 1.65fr) minmax(100px, 1fr) 106px 86px;
    padding: 14px 10px;
    gap: 10px;
  }
  .managed .id-cell, .managed .phase-cell { display: none; }
  .managed .stage-line { grid-column: 2 / -1; }
}
@container managed-table (max-width: 619px) {
  .managed .task-row { grid-template-columns: 22px minmax(0, 1fr) auto; }
  .managed .title-cell { grid-column: 2; grid-row: 1; }
  .managed .status-pill { grid-column: 3; grid-row: 1; }
  .managed .path-cell, .managed .stage-line { grid-column: 1 / -1; }
  .managed .progress-cell { grid-column: 1 / 3; justify-self: start; }
}
.task-row:last-child {
  border-bottom: 0;
}

.task-row.head {
  background: var(--mm-surface);
  color: var(--mm-muted);
  font-size: var(--mm-font-size-sm);
  font-weight: var(--mm-font-weight-semibold);
}

.task-row.head > span,
.select-cell,
.id-cell,
.phase-cell,
.progress-cell,
.status-pill {
  justify-self: center;
}

.action-cell {
  display: flex;
  justify-content: center;
}

.action-cell button {
  min-height: 34px;
  padding: 0 12px;
  border: 1px solid var(--mm-border);
  border-radius: var(--mm-radius-sm);
  background: var(--mm-control-bg);
  color: var(--mm-text);
  cursor: pointer;
  font: inherit;
}

.action-cell button:hover:not(:disabled) {
  border-color: var(--mm-primary);
  color: var(--mm-primary);
}

.action-cell button:disabled {
  cursor: wait;
  opacity: .55;
}

.task-row.head > span:nth-child(3),
.task-row.head > span:nth-child(5) {
  justify-self: start;
}

.task-row strong {
  display: block;
  min-width: 0;
  font-weight: var(--mm-font-weight-semibold);
}

.task-row em {
  display: block;
  margin-top: 3px;
  color: var(--mm-muted);
  font-size: var(--mm-font-size-sm);
  font-style: normal;
}

.select-cell {
  width: 18px;
  min-height: 18px;
}

.id-cell {
  overflow: visible;
  max-width: 100%;
  color: var(--mm-text);
  font-size: var(--mm-font-size-sm);
  font-variant-numeric: tabular-nums;
  justify-self: stretch;
  line-height: 1.2;
  text-align: left;
  text-overflow: clip;
  white-space: nowrap;
}

.title-cell {
  display: grid;
  gap: 2px;
  min-width: 0;
  justify-self: stretch;
  text-align: left;
}

.title-cell strong,
.title-cell em {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mm-pill {
  display: inline-flex;
  justify-content: center;
  min-width: 84px;
}

.path-cell {
  min-width: 0;
}

.path-cell p {
  overflow: hidden;
  margin: 0;
  color: var(--mm-muted);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.progress-cell {
  display: grid;
  grid-template-columns: minmax(260px, 1fr) 44px;
  gap: 10px;
  align-items: center;
  width: 100%;
  max-width: 420px;
}

.progress-track {
  overflow: hidden;
  height: 7px;
  border-radius: 999px;
  background: var(--mm-surface);
}

.progress-track i {
  display: block;
  width: 0;
  height: 100%;
  border-radius: inherit;
  background: color-mix(in srgb, var(--mm-muted) 35%, var(--mm-surface));
  transition: width .25s ease;
}

.progress-track.completed i {
  background: color-mix(in srgb, var(--mm-muted) 35%, var(--mm-surface));
}

.progress-track.detached i {
  background: color-mix(in srgb, var(--mm-muted) 55%, var(--mm-surface));
}

.progress-track.failed i {
  background: var(--mm-danger);
}

.progress-track.queued i,
.progress-track.idle i {
  background: color-mix(in srgb, var(--mm-muted) 28%, var(--mm-surface));
}

.progress-cell:has(.progress-track.completed) strong { color: var(--mm-success); }
.progress-cell strong {
  color: var(--mm-primary);
  font-size: var(--mm-font-size-sm);
  font-weight: var(--mm-font-weight-semibold);
  text-align: right;
}

.progress-detail {
  overflow: hidden;
  margin-top: 6px;
  color: var(--mm-muted);
  font-size: var(--mm-font-size-sm);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.progress-detail.failure {
  display: block;
  color: var(--mm-danger);
  white-space: normal;
  overflow-wrap: anywhere;
}

.status-pill {
  display: inline-flex;
  justify-content: center;
  min-width: 96px;
  min-height: 28px;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--mm-surface);
  color: var(--mm-muted);
  font-weight: var(--mm-font-weight-medium);
}

.status-pill.running,
.status-pill.failed,
.status-pill.translating {
  background: var(--mm-primary-soft);
  color: var(--mm-primary);
}

.status-pill.completed {
  background: var(--mm-success-soft);
  color: var(--mm-success);
}

.status-pill.detached {
  background: var(--mm-surface);
  color: var(--mm-muted);
}

</style>
