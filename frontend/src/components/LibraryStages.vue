<template>
  <ol class="library-stages" :class="{ legacy: stages.length === 3 }" aria-label="任务阶段进度">
    <li v-for="stage in stages" :key="stage.key" :class="stage.state"
        :aria-current="active === stage.key && stage.state !== 'done' ? 'step' : undefined">
      <div class="stage-mark" aria-hidden="true">
        <span :style="{ width: (stage.percent ?? 0) + '%' }"></span>
      </div>
      <b>{{ stage.name }}</b>
      <span class="stage-value">
        {{ stage.text }}<span v-if="stage.percent != null && stage.state !== 'done'" class="number">{{ stage.percent }}%</span>
      </span>
    </li>
  </ol>
</template>

<script setup>
defineProps({ stages: { type: Array, required: true }, active: String })
</script>

<style scoped>
.library-stages {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 8px;
  list-style: none;
  margin: 0;
  padding: 0;
  font-size: var(--mm-font-size-sm);
  color: var(--mm-muted);
}
.library-stages.legacy { grid-template-columns: repeat(3, minmax(0, 1fr)); }
li { min-width: 0; }
.stage-mark {
  background: var(--mm-border);
  height: 3px;
  border-radius: 5px;
  overflow: hidden;
  margin-bottom: 6px;
}
.stage-mark span {
  display: block;
  height: 100%;
  background: currentColor;
  transition: width .25s ease;
}
b { font-weight: var(--mm-font-weight-medium); }
.stage-value { display: block; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.number { margin-inline-start: 4px; white-space: nowrap; }
.done { color: var(--mm-success); }
.running { color: var(--mm-primary-hover, var(--mm-primary)); }
.waiting, .deferred { color: var(--mm-warning); }
.held { color: var(--mm-danger); }
[aria-current] b { font-weight: var(--mm-font-weight-semibold); }
[aria-current] .stage-mark { background: color-mix(in srgb, currentColor 30%, var(--mm-surface)); }
.done b, .deferred b { color: var(--mm-text); }
@container managed-table (max-width: 939px) {
  .library-stages { gap: 10px 5px; }
  .number { display: block; margin-inline-start: 0; }
}
@container managed-table (max-width: 619px) {
  .library-stages { grid-template-columns: 1.15fr 1.15fr 1fr 1fr; }
  .stage-value { text-wrap: balance; }
}
@container managed-table (max-width: 259px) {
  .library-stages { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  li:last-child { grid-column: 1 / -1; }
  li:last-child .stage-value { display: inline; margin-left: 8px; }
}
</style>
