<script setup>
import { onMounted, ref } from 'vue'
import { Copy, X } from '@lucide/vue'
import BaseButton from '../../src/components/ui/BaseButton.vue'
import { dateTime, elapsed } from './presentation.mjs'

defineProps({ job: Object, worker: Object })
defineEmits(['close'])
const dialog = ref(null)
onMounted(() => dialog.value.showModal())
</script>

<template>
  <dialog ref="dialog" aria-labelledby="task-name" @close="$emit('close')" @click.self="dialog.close()">
    <article>
      <div class="row-title">
        <span>{{ job.type_label }} · <span :class="job.group">{{ job.label }}</span></span>
        <BaseButton variant="ghost" size="sm" aria-label="关闭详情" @click="dialog.close()"><X/></BaseButton>
      </div>
      <h2 id="task-name">{{ job.name }}</h2>
      <dl>
        <dt>任务 ID</dt><dd>{{ job.id }}</dd>
        <dt>输入路径</dt><dd>{{ job.path || '—' }}</dd>
        <template v-if="job.model && job.model !== job.name">
          <dt>{{ job.type === 'transcode' ? '目标编码' : job.type === 'translation' ? '翻译服务' : '识别模型' }}</dt>
          <dd>{{ job.model }}</dd>
        </template>
        <dt>当前阶段</dt><dd>{{ job.stage || job.message || job.label }}</dd>
        <dt>进度</dt><dd>{{ job.progressText || '—' }}</dd>
        <dt>开始时间</dt><dd>{{ dateTime(job.started_at) }}</dd>
        <dt>结束时间</dt><dd>{{ dateTime(job.finished_at) }}</dd>
        <dt>耗时</dt><dd>{{ elapsed(job, worker.status.updated_at) }}</dd>
        <template v-if="job.error"><dt>错误摘要</dt><dd class="failed">{{ job.error }}</dd></template>
        <template v-if="job.retry_hint"><dt>下一步</dt><dd>{{ job.retry_hint }}</dd></template>
      </dl>
      <div class="actions">
        <BaseButton v-if="job.error" @click="worker.copy(job.error, '错误信息已复制')"><Copy/>复制错误信息</BaseButton>
        <BaseButton :disabled="worker.busy.diagnostics" @click="worker.diagnostics"><Copy/>复制诊断</BaseButton>
      </div>
      <p v-if="worker.notice" class="caption" role="status">{{ worker.notice }}</p>
    </article>
  </dialog>
</template>
