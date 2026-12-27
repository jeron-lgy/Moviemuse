<template>
  <article class="work" :class="{chosen:selected,review:advice?.review}">
    <header class="tools">
      <label><input type="checkbox" :checked="selected" :aria-label="'选择 '+group.code" @change="emit('select')">{{ group.code }}</label>
      <span class="muted">{{ summary }}</span>
      <b v-if="advice?.review" class="review-tag">需核对</b>
      <span v-else-if="advice?.preserved" class="chip">已保护</span>
      <span v-for="k in group.kinds" :key="k" class="chip">{{ kinds[k] }}</span>
      <span class="grow"></span>
      <button v-if="group.duplicate" @click="emit('decide',[])">全部保留</button>
      <button v-if="group.duplicate" @click="emit('remember')">{{ group.remembered?'解除保留':'加入保留名单' }}</button>
      <button @click="emit('details')">详情</button>
    </header>
    <div class="versions">
      <section v-for="f in group.files" :key="f.key" :class="[state(f),{best:advice?.best===f.key}]">
        <div class="version-top">
          <CheckCircle2 v-if="state(f)==='keep'" :size="19"/>
          <Archive v-else-if="state(f)==='drop'" :size="19"/>
          <FileVideo v-else :size="19"/>
          <strong :title="f.path">{{ filename(f.path) }}</strong>
          <small>{{ f.pending?'已移除':size(f.size) }}</small>
        </div>
        <div class="directory" :title="f.path">{{ dir(f.path) }}</div>
        <div class="tools tags">
          <b>{{ advice?.best===f.key?'首选保留':state(f)==='keep'?'保留':state(f)==='drop'?'待回收':advice?.review?'暂留核对':group.status }}</b>
          <span v-if="advice?.labels[f.key]" class="chip">优先级 {{ advice.labels[f.key] }}</span>
          <span v-for="s in features(f)" :title="f.sha256 || s" :key="s" class="chip">{{ s }}</span>
        </div>
        <footer class="tools">
          <span class="grow muted">{{ f.pending?f.reason:f.busy_reason || f.protected || advice?.priority?.[f.key] || (state(f)==='drop'?(advice?'整文件校验一致':'手动标记'):'') }}</span>
          <template v-if="group.duplicate && !group.remembered">
            <button v-if="state(f)==='drop'" @click="emit('decide',decision.filter(k=>k!==f.key))">改为保留</button>
            <button v-else-if="!f.protected" :disabled="decision.length===group.files.length-1" @click="emit('decide',[...decision,f.key])">标记回收</button>
            <button v-if="canKeep(f)" @click="emit('decide',group.files.filter(r=>r!==f).map(r=>r.key))">只留此版</button>
          </template>
        </footer>
      </section>
    </div>
    <p v-if="advice" class="note">{{ advice.message }}</p>
  </article>
</template>
<script setup>
import { computed } from 'vue'
import { Archive,CheckCircle2,FileVideo } from '@lucide/vue'
import { filename,dir,features,size,kinds } from '../lib/library.mjs'
const props=defineProps({group:Object, selected:Boolean, decision:{type:Array,default:()=>[]}, planned:Boolean, advice:Object})
const emit=defineEmits(['select','decide','remember','details'])
const summary=computed(()=>{
  if(props.group.pending)return '播放版已移除'
  const count=props.group.files.length
  return (props.planned||props.group.remembered) ? '保留 '+(count-props.decision.length)+' 版 · 待回收 '+props.decision.length+' 版' : count+' 个版本'
})
function state(f){
  if(props.advice?.best===f.key)return 'keep'
  if(!props.planned&&!props.group.remembered&&!props.advice?.preserved)return 'undecided'
  return props.decision.includes(f.key)?'drop':'keep'
}
function canKeep(f){return f.size>0 && props.group.files.every(r=>r===f || !r.protected)}
</script>
<style scoped>
.work{border:1px solid var(--mm-border);border-radius:var(--mm-radius-md);background:var(--mm-card-bg);overflow:hidden}
.work.chosen{border-color:var(--mm-primary)}
.work header{padding:14px 17px;border-bottom:1px solid var(--mm-border);gap:14px}
.work label{display:flex;gap:10px;align-items:center;font-weight:650;font-size:16px}
.work button{font-size:13px;font-weight:550}
.work button:hover{color:var(--mm-primary)}
.versions{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,350px),1fr));gap:12px;padding:14px}
.versions section{min-width:0;border:1px solid var(--mm-border);border-radius:10px;padding:15px;display:flex;flex-direction:column;gap:9px;background:var(--mm-surface);--tone:var(--mm-muted)}
.versions .keep{--tone:var(--mm-success);border-color:var(--mm-success-border);background:var(--mm-success-soft)}
.versions .best{box-shadow:inset 0 0 0 1px var(--mm-success)}
.versions .drop{--tone:var(--mm-warning);border-color:var(--mm-warning);background:var(--mm-warning-soft)}
.versions .drop .version-top strong{text-decoration:line-through}
.review-tag{border-radius:6px;padding:3px 7px;font-size:12px;background:var(--mm-warning-soft);color:var(--mm-warning)}
.review .note{color:var(--mm-text)}
.version-top{display:grid;grid-template-columns:auto 1fr auto;gap:9px;align-items:start}
.version-top svg,.tags b{color:var(--tone)}
.version-top strong{overflow-wrap:anywhere;line-height:1.42}
.version-top small,.directory{color:var(--mm-muted);font-size:13px}
.directory{font-family:ui-monospace,monospace;overflow-wrap:anywhere}
.tags{margin-bottom:6px}
.tags b{font-size:13px}
.versions footer{margin-top:auto;border-top:1px solid color-mix(in srgb,var(--tone) 22%, transparent);padding-top:11px}
.note{font-size:13px;padding:0 15px 13px;color:var(--mm-muted)}
</style>
