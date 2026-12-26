<script setup>
import { Copy } from '@lucide/vue'
import { dateTime } from './presentation.mjs'
defineProps({ worker: Object })
</script>

<template>
  <div class="pairing">
    <h2>一次性配对码</h2>
    <button class="code" :disabled="!worker.status.pairing?.code" title="复制配对码"
      @click="worker.copy(worker.status.pairing.code, '配对码已复制')">
      {{ String(worker.status.pairing?.code || '------').replace(/^(.{3})/, '$1 ') }}<Copy :size="18"/>
    </button>
    <small>{{ worker.status.pairing?.expires_at ? dateTime(worker.status.pairing.expires_at) + ' 前有效' : '等待生成配对码' }}</small>
    <p>在 MovieMuse 控制端选择「{{ worker.status.software_update?.channel === 'beta' ? '扫描 Beta' : '自动扫描' }}」，找到 {{ worker.status.hostname }}，输入上方配对码。</p>
  </div>
</template>
