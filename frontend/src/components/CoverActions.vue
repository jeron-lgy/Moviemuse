<template>
  <div ref="frame" class="cover-frame" :class="{ expanded, dismissed, keyboard }"
    @pointerenter="onEnter" @pointerleave="onLeave" @focusout="onBlur" @focusin="onFocus"
    @pointerdown="keyboard = false" @keydown.esc="escape" @keydown.tab="showKeyboard">
    <slot />
    <button ref="toggle" type="button" class="touch-actions" :aria-expanded="expanded"
      :aria-label="expanded ? '收起封面操作' : '展开封面操作'" @click.stop="setExpanded(!expanded)">
      <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
        stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path :d="expanded ? 'M6 6l12 12M6 18L18 6' : 'M5 15l7-7 7 7'" />
      </svg>
    </button>
    <div v-if="$slots.menu" class="cover-menu"><slot name="menu" /></div>
    <div class="cover-actions" @click.capture="onAction"><slot name="actions" /></div>
  </div>
</template>

<script setup>
import { onBeforeUnmount, ref } from 'vue'

const emit = defineEmits(['dismiss'])
const frame = ref(null)
const toggle = ref(null)
const expanded = ref(false)
const dismissed = ref(false)
const keyboard = ref(false)

function showKeyboard() {
  keyboard.value = true
  dismissed.value = false
}

function onFocus(event) {
  if (event.target.matches(':focus-visible') && !dismissed.value) showKeyboard()
}

function outside(event) {
  if (!frame.value?.contains(event.target)) setExpanded(false)
}

function setExpanded(value) {
  expanded.value = value
  if (value) {
    dismissed.value = false
    document.addEventListener('pointerdown', outside, true)
  } else {
    document.removeEventListener('pointerdown', outside, true)
    emit('dismiss')
  }
}

function escape(event) {
  if (event.target === frame.value?.firstElementChild && !expanded.value) return
  event.stopPropagation()
  const target = expanded.value ? toggle.value : frame.value?.firstElementChild
  setExpanded(false)
  keyboard.value = false
  dismissed.value = true
  target?.focus({ preventScroll: true })
}

function onEnter(event) {
  if (event.pointerType === 'mouse') dismissed.value = false
}

function onLeave(event) {
  if (event.pointerType !== 'mouse') return
  dismissed.value = false
  if (!frame.value?.querySelector(':focus-visible')) setExpanded(false)
}

function onBlur(event) {
  if (frame.value?.contains(event.relatedTarget)) return
  keyboard.value = false
  dismissed.value = false
  setExpanded(false)
}

function onAction(event) {
  if (expanded.value && event.target.closest('button')) setExpanded(false)
}

onBeforeUnmount(() => document.removeEventListener('pointerdown', outside, true))
</script>

<style scoped>
.cover-frame {
  container: cover / inline-size;
  position: relative;
  isolation: isolate;
  min-width: 0;
  width: 100%;
  align-self: start;
  --cover-shade: rgba(8, 12, 22, .83);
}
.cover-frame :deep(> button:first-child) { overflow: hidden; padding: 0; }
.cover-frame :deep(> button:first-child img) { transition: transform .28s ease; }
.cover-actions, .cover-menu {
  position: absolute;
  visibility: hidden;
  opacity: 0;
  pointer-events: none;
  transition: opacity .16s ease;
}
.cover-actions {
  inset: auto 0 0;
  display: flex;
  gap: 6px;
  align-items: end;
  padding: 28px 10px 10px;
  background: linear-gradient(transparent, var(--cover-shade));
  z-index: 1;
}
.cover-actions :deep(.mm-button) {
  flex: 1 1 auto;
  font-size: var(--mm-font-size-sm);
  padding: 0 8px;
  min-width: 0;
  min-height: 34px;
  height: auto;
  white-space: nowrap;
  box-shadow: 0 1px 6px rgba(0,0,0,.12);
}
.cover-menu { top: 8px; right: 8px; z-index: 3; }
.cover-menu :deep(.more-trigger), .touch-actions {
  background: rgba(15, 17, 25, .6);
  border-radius: 50%;
  color: white;
  border: 1px solid rgba(255,255,255,.23);
}
.cover-menu :deep(.more-panel) { min-width: min(150px, 90cqi); top: 36px; }
.touch-actions {
  display: none;
  place-items: center;
  position: absolute;
  top: 8px;
  left: 8px;
  z-index: 2;
  width: 34px;
  height: 34px;
}
.cover-frame:not(.dismissed):is(.expanded, .keyboard, :has(:focus-visible)) :is(.cover-actions, .cover-menu) {
  visibility: visible;
  opacity: 1;
}
.cover-frame :deep(.cover-actions > *), .cover-frame .cover-menu :deep(> *) { pointer-events: auto; }
@media (hover: hover) and (pointer: fine) {
  .cover-frame:hover:not(.dismissed) :is(.cover-actions, .cover-menu) { visibility: visible; opacity: 1; }
  .cover-frame:hover :deep(> button:first-child img) { transform: scale(1.045); }
}
@media (hover: none), (any-pointer: coarse) {
  .touch-actions { display: grid; }
  .cover-frame.expanded :deep(> button:first-child img) { transform: scale(1.045); }
}
@container cover (max-width: 224px) {
  .cover-actions { padding: 18px 6px 6px; gap: 4px; }
  .cover-actions :deep(.mm-button) { padding: 0 4px; min-height: 31px; font-size: 12px; }
  .cover-menu { top: 4px; right: 4px; }
  .touch-actions { top: 4px; left: 4px; }
}
@media (prefers-reduced-motion: reduce) {
  .cover-frame :deep(> button:first-child img) { transition: none; transform: none !important; }
  .cover-actions, .cover-menu { transition: none; }
}
</style>
