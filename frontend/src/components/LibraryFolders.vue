<template>
  <div class="library-paths tools">
    <strong><FolderOpen :size="17"/>扫描目录 <span>{{ scan.selected_scan_dirs.length }}</span></strong>
    <div class="tools path-chips">
      <button v-for="p in scan.selected_scan_dirs" :key="p" :disabled="locked" :aria-label="'移出扫描范围 '+p" title="移出扫描范围，保存后生效" @click="open(p)">
        {{ p }} <X :size="14"/>
      </button>
      <BaseButton size="sm" :disabled="locked" @click="open()"><FolderPlus :size="16"/>选择目录</BaseButton>
    </div>
    <dialog class="library-dialog" ref="box" aria-label="选择扫描目录" @cancel="saving && $event.preventDefault()">
      <header><h2>选择扫描目录</h2><button aria-label="关闭选择目录" :disabled="saving" @click="box.close()"><X :size="20"/></button></header>
      <main>
        <div class="tools">
          <strong>已选 {{ selected.length }} 个目录</strong>
          <span class="grow"></span>
          <BaseButton size="sm" :disabled="!scan.playback_dirs.length" @click="selected=[...scan.playback_dirs]">全部播放库</BaseButton>
          <button @click="selected=[]">清空选择</button>
        </div>
        <div class="tools path-chips selected-paths">
          <button v-for="p in selected" :key="p" @click="remove(p)">{{ p }} <X :size="14"/></button>
          <span class="muted" v-if="!selected.length">请至少选择一个目录</span>
        </div>
        <div class="tools crumbs">
          <button @click="browse(-1)">媒体目录</button>
          <template v-for="(level,i) in stack" :key="level.path"><ChevronRight :size="14"/><button @click="browse(i)">{{ level.path.split(/[\\/]/).pop() }}</button></template>
          <span class="grow"></span>
          <label class="hub-search"><Search :size="15"/><input v-model.trim="query" aria-label="查找目录" placeholder="查找目录"></label>
        </div>
        <div class="folders">
          <div class="tools" v-for="path in dirs" :key="path">
            <label><input type="checkbox" :checked="selected.includes(path)" @change="toggle(path)"/><Folder :size="17"/> {{ path }}</label>
            <button :disabled="loading" @click="children(path)">下级目录 <ChevronRight :size="14"/></button>
          </div>
          <p v-if="!dirs.length" class="muted">没有匹配的目录</p>
        </div>
        <p class="muted">保存后重新扫描才会更新结果。移出扫描范围不会移动或删除文件，Jellyfin 已入库影片仍会显示。</p>
      </main>
      <footer><span class="warn">{{ error }}</span>
        <BaseButton :disabled="saving" @click="box.close()">取消</BaseButton>
        <BaseButton variant="primary" :disabled="!selected.length || saving || locked" @click="save">{{ saving?'保存中…':'保存扫描范围' }}</BaseButton>
      </footer>
    </dialog>
  </div>
</template>
<script setup>
import { ref,computed } from 'vue'
import { Folder,FolderOpen,FolderPlus,Search,ChevronRight,X } from '@lucide/vue'
import { BaseButton } from './ui'
import { api } from '../lib/api'
import { toggleDirectory } from '../lib/library.mjs'
const props=defineProps({scan:Object,locked:Boolean})
const emit=defineEmits(['refresh'])
const box=ref(null),selected=ref([]),stack=ref([]),query=ref(''),error=ref(''),saving=ref(false),loading=ref(false)
let request=0
const dirs=computed(()=>{
  const items=stack.value.at(-1)?.paths || [...new Set([...props.scan.playback_dirs,...props.scan.selectable_scan_dirs])]
  return items.filter(p=>p.toLowerCase().includes(query.value.toLowerCase()))
})
function remove(path){selected.value=selected.value.filter(p=>p!==path)}
function toggle(path){selected.value=toggleDirectory(selected.value,path)}
function open(except){
  selected.value=props.scan.selected_scan_dirs.filter(p=>p!==except)
  browse(-1)
  box.value.showModal()
}
defineExpose({open})
function browse(index){
  request++
  loading.value=false
  stack.value=stack.value.slice(0,index+1)
  error.value=query.value=''
}
async function children(path){
  const id=++request
  loading.value=true
  error.value=''
  try{
    const {paths}=await api('/api/scan/children?path='+encodeURIComponent(path))
    if(id!==request)return
    if(!paths.length){error.value='这个目录没有可选的下级目录';return}
    stack.value.push({path,paths})
    query.value=''
    box.value.querySelector('.folders').scrollTop=0
  }catch(e){if(id===request)error.value=e.message}
  finally{if(id===request)loading.value=false}
}
async function save(){
  if(saving.value || !selected.value.length || props.locked)return
  saving.value=true
  const form=new FormData()
  selected.value.forEach(p=>form.append('paths',p))
  try{
    const res=await api('/api/scan/selection',{method:'POST',body:form})
    emit('refresh','扫描范围已保存，请重新扫描。')
    if(res.selected_scan_dirs.length!==selected.value.length)throw Error('部分目录不可用，请重新确认范围')
    box.value.close()
  }catch(e){error.value=e.message}finally{saving.value=false}
}
</script>
<style scoped>
.library-paths{padding-bottom:12px;margin-bottom:12px;border-bottom:1px solid var(--mm-border)}
.library-paths strong,.folders label,.folders button,.crumbs button{display:inline-flex;align-items:center;gap:7px}
.library-paths strong span,.crumbs button,.folders button{color:var(--mm-primary)}
.path-chips{flex:1;min-width:min(100%,240px)}
.path-chips button:not(.mm-button){display:inline-flex;align-items:center;gap:9px;padding:7px 10px;color:var(--mm-text);border:1px solid var(--mm-border);border-radius:8px;background:var(--mm-surface);overflow-wrap:anywhere;text-align:left;max-width:100%}
.path-chips button:not(.mm-button):hover{border-color:var(--mm-primary);color:var(--mm-primary)}
.path-chips :deep(svg),.folders :deep(svg){flex:none}
.selected-paths{margin:12px 0 18px;max-height:20dvh;overflow:auto}
.crumbs button{overflow-wrap:anywhere}
.folders{max-height:36dvh;overflow:auto;margin:12px 0}
.folders>div{padding:11px 4px;border-bottom:1px solid var(--mm-border)}
.folders label{flex:1;min-width:0;overflow-wrap:anywhere;cursor:pointer}
.folders button{font-size:13px}
</style>
