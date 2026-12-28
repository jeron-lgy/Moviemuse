<template>
  <details v-if="versions?.length" class="release-history">
    <summary>历史 {{ versions.length }} 版 <small>{{ summary }}</small></summary>
    <article v-for="v in versions" :key="v.id || v.hash">
      <div class="tools">
        <strong>{{ editionName(v) || '旧版' }}</strong>
        <span v-if="v.at">{{ date(v.at) }}</span>
        <BaseButton v-if="v.task" size="sm" @click="$emit('task', v.task)">查看旧版任务</BaseButton>
      </div>
      <p v-if="v.video_present!==undefined">
        <b :class="{amber:!v.video_present}">{{ v.video_present?'旧版已保留':'旧版未找到' }}</b>
        · <b :class="{amber:!v.subtitle_present}">{{ v.subtitle_present?'旧字幕已保留':'旧字幕未找到' }}</b>
      </p>
      <p>原种 {{ v.hash.slice(0,8) }}…{{ v.seed_state?' · '+seedLabel(v.seed_state):'' }}</p>
      <details class="paths">
        <summary>路径与完整种子哈希</summary>
        <p>旧版成品 · {{ v.path }}</p>
        <p>旧版字幕 · {{ v.subtitle }}</p>
        <p v-if="v.source">原片 · {{ v.source }}</p>
        <p>原种 · {{ v.hash }}</p>
      </details>
    </article>
    <p>历史记录仅供追溯。洗版备份不参与重复整理。</p>
  </details>
</template>

<script setup>
import { computed } from 'vue'
import { BaseButton } from './ui'
import { date, editionName, seedLabel } from '../lib/library.mjs'
const props = defineProps({versions:Array})
defineEmits(['task'])
const summary = computed(() => {
  const missing = props.versions.filter(v => v.video_present===false || v.subtitle_present===false)
  return missing.length ? missing.length+' 版有缺失文件' : '查看旧版、字幕和种子记录'
})
</script>

<style scoped>
.release-history {margin-top:10px;overflow-wrap:anywhere}
.release-history summary {font-size:14px}
.release-history small,.release-history article span {font-size:var(--mm-font-size-sm);font-weight:400;color:var(--mm-muted)}
.release-history small {margin-left:6px}
.release-history article {margin:10px 0;padding:10px 14px;background:var(--mm-surface);border-radius:var(--mm-radius-sm);font-size:14px}
.release-history article b {font-weight:500}
.release-history .paths summary{font-size:13px;font-weight:500;color:var(--mm-muted)}
</style>
