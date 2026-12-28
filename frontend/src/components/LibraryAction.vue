<template>
  <dialog ref="box" aria-labelledby="action-title" class="library-dialog" @close="emit('close')" @cancel="busy && $event.preventDefault()">
    <header><h2 id="action-title">{{ result?'处理结果':review?'确认回收清单':heading }}</h2>
      <button :disabled="!!busy" aria-label="关闭" @click="box.close()"><X :size="21"/></button></header>
    <main>
      <template v-if="result">
        <h3>已回收 {{ result.done.length }} 项 · 跳过 {{ result.skipped.length }} 项</h3>
        <p>{{ result.warning || '在回收站查看文件和种子备份。' }}</p>
      </template>
      <template v-else-if="review">
        <h3>本次回收及关联操作</h3>
        <div class="totals">
          <span v-for="(title,k) in labels" :key="k">{{ title }} <strong>{{ totals[k] }}</strong></span>
        </div>
        <p>涉及文件 {{ size(totals.bytes) }}，移入回收站不会立即释放空间。保护期至少 7 天。</p>
        <div v-if="review.items.length" class="retained">
          <strong>仍会保留</strong>
          <span v-if="mode==='duplicates'">{{ groups.reduce((s,g)=>s+g.files.length,0)-review.items.length }} 版、种子和订阅。仅回收列出的版本及配套文件。</span>
          <span v-else-if="mode==='playback'">独立原片、工作副本、种子和订阅。</span>
          <span v-else-if="mode==='source'">播放版、播放字幕和订阅。</span>
          <span v-else>清单外的文件和种子。整部清理包含已选影片的全部在库版本。</span>
          <span v-if="historyCount">另保留 {{ historyCount }} 版洗版备份、旧字幕和历史种子。展开影片查看明细。</span>
        </div>
        <template v-if="mode==='duplicates'">
          <p v-if="distinctCount" class="amber">{{ distinctCount }} 份未确认内容相同。不同版本的画面、时长和字幕可能不同。</p>
          <template v-if="subtitleCount">
            <div class="subtitle-summary">
              <strong>保留 {{ subtitleCount }} 个外挂字幕文件</strong>
              <span v-for="(title,k) in actions" :key="k">{{ title }} {{ subtitleStats[k] }}</span>
            </div>
            <p>原字幕随视频进入回收站。新字幕单独保存，不覆盖原有字幕。时长接近也可能错轴，请在播放时确认。</p>
            <p v-if="subtitleStats.archive" class="amber">不适合直接挂载的字幕会放到保留版旁的 .moviemuse-subtitles 目录。展开影片查看路径。</p>
          </template>
        </template>
        <p v-if="hidden" class="warn">已选范围内有 {{ hidden }} 部不在当前筛选结果中，请核对下方清单。</p>
      </template>
      <template v-else>
        <p>已选 {{ groups.length }} 部<span v-if="hidden">，含 {{ hidden }} 部不在当前筛选内</span>。{{ mode==='subtitle'?'选择要生成字幕的具体文件。':mode==='block'?'按番号阻止后续下载，保留现有文件与种子。':'' }}</p>
        <template v-if="!simple">
          <div v-if="initial!=='duplicates'" class="choices">
            <label v-for="k in ['playback','source','all']" :key="k">
              <input type="radio" :value="k" v-model="mode">{{ modes[k] }}
            </label>
          </div>
          <p>{{ modeHelp[mode] }}</p>
          <label v-if="mode==='all'"><input type="checkbox" v-model="block">同时加入不再下载</label>
        </template>
        <p class="warn" v-if="excluded">{{ excluded }} 部没有符合此范围的文件，将不参与操作。</p>
        <p v-if="mode==='all'" class="warn">整部清理包含已选影片的所有版本，包括拟保留的文件。仅移除多余版本请返回版本对比，标记后选择「移入回收站」。</p>
        <div v-if="mode==='block'" class="record">{{ groups.map(g=>g.code).join('、') }}</div>
        <template v-else>
          <label v-if="editable && rows.length" class="pick-all"><input type="checkbox" :checked="ready.length===rows.length" @change="picked=$event.target.checked?rows.map(f=>f.key):[]">全选以下文件（{{ rows.length }}）</label>
          <label class="record" v-for="f in rows" :key="f.key">
            <input v-if="editable" type="checkbox" :value="f.key" v-model="picked">
            <span><strong>{{ f.number || f.av }} · {{ f.pending?'已移除':size(f.size) }}</strong>
            <small>{{ f.path }}</small><small v-if="f.original && ['source','all'].includes(mode)">关联原片 · {{ f.original }}</small>
            <small v-if="f.pending" class="warn">外部已移除的播放文件无法恢复。{{ f.reason }}</small>
            <small v-if="mode==='subtitle' && f.subtitle">现有字幕 · {{ f.subtitle }}</small></span>
          </label>
        </template>
      </template>
      <p v-if="skipped.length" class="warn">跳过 {{ skipped.length }} 项</p>
      <div class="record warn" v-for="s in skipped" :key="s.path">{{ s.reason }} · {{ s.path }}</div>
      <template v-if="review && !result">
        <details v-for="i in review.items" :key="i.path" class="record">
          <summary>{{ i.av || filename(i.path) }} · {{ i.files.length }} 个文件 {{ i.hash?'· 移除种子':'' }} {{ i.unsubscribe?'· 取消订阅':'' }} {{ i.block?'· 不再下载':'' }}
            <span v-if="i.previous_versions?.length" class="green">保留 {{ i.previous_versions.length }} 个历史版本</span>
            <template v-if="mode==='duplicates'">
              <span class="muted">{{ i.selection_reason || '手动标记' }} · 保留字幕 {{ i.subtitles?.length || 0 }} 份</span>
              <span v-if="!i.identical && kept[i.path]?.difference" class="amber">{{ kept[i.path].difference }}</span>
              <span v-for="p in kept[i.path]?.paths" :key="p" class="green">保留　{{ p }}</span>
              <span class="amber">回收　{{ i.path }}</span>
            </template>
          </summary>
          <p v-if="i.hash">先备份再移除 qB 种子 · {{ i.hash }}</p>
          <LibraryHistory :versions="i.previous_versions"/>
          <p v-for="op in i.subtitles" :key="op.source" class="green">{{ actions[op.action] }} · {{ filename(op.source) }} → {{ op.target }}</p>
          <p v-for="f in i.files" :key="f.path">{{ f.role }} · {{ size(f.size) }} {{ f.links>1?'· 硬链接':'' }} · {{ f.path }}</p>
        </details>
      </template>
    </main>
    <footer>
      <span class="warn">{{ error || busy }}</span>
      <BaseButton :disabled="!!busy" @click="box.close()">{{ result?'完成':'取消' }}</BaseButton>
      <BaseButton v-if="review && !result && mode!=='duplicates'" :disabled="!!busy" @click="review=null;error=''">返回调整</BaseButton>
      <BaseButton v-if="!result" :disabled="!!busy || disabled" :variant="review?'danger':'primary'" @click="proceed">{{ cta }}</BaseButton>
    </footer>
  </dialog>
</template>
<script setup>
import { ref,computed,onMounted,watch } from 'vue'
import { X } from '@lucide/vue'
import { BaseButton } from './ui'
import LibraryHistory from './LibraryHistory.vue'
import { postJson } from '../lib/api'
import { subtitleLink } from '../lib/taskLinks.mjs'
import { modes,modeHelp,targets,tally,size,filename,versionDifference } from '../lib/library.mjs'
const props=defineProps({groups:Array,decisions:Object,initial:String,hidden:Number,suggested:Array})
const emit=defineEmits(['close','changed'])
const box=ref(null),busy=ref(''),error=ref(''),mode=ref(props.initial),block=ref(false)
const picked=ref([]),review=ref(null),result=ref(null)
const labels={play:'回收播放版',raw:'回收原片',copies:'转码副本',side:'配套文件',seeds:'移除种子',subscriptions:'取消订阅',blocks:'不再下载'}
const simple=computed(()=>['subtitle','block'].includes(mode.value))
const editable=computed(()=>['subtitle','playback','source'].includes(mode.value))
const heading=computed(()=>({subtitle:'生成字幕',block:'加入不再下载',duplicates:'整理重复版本'}[mode.value]||'选择清理范围'))
const rows=computed(()=>targets(props.groups,mode.value,props.decisions))
const excluded=computed(()=>simple.value&&mode.value==='block'?0:props.groups.length-new Set(rows.value.map(f=>f.work)).size)
const ready=computed(()=>{
  const keys=new Set(picked.value)
  return editable.value?rows.value.filter(f=>keys.has(f.key)):rows.value
})
const totals=computed(()=>tally(review.value.items))
const historyCount=computed(()=>review.value.items.reduce((n,i)=>n+(i.previous_versions?.length||0),0))
const distinctCount=computed(()=>review.value.items.filter(i=>!i.identical).length)
const actions={attach:'另存到播放版',reuse:'复用已有字幕',archive:'单独归档'}
const subtitleStats=computed(()=>{
  const counts={attach:0,reuse:0,archive:0}
  for(const item of review.value.items)for(const op of item.subtitles||[])counts[op.action]++
  return counts
})
const subtitleCount=computed(()=>Object.values(subtitleStats.value).reduce((a,b)=>a+b,0))
const kept=computed(()=>{
  const drops=new Set(review.value.items.map(i=>i.path))
  const result={}
  for(const g of props.groups){
    const keep=g.files.filter(f=>!drops.has(f.path))
    for(const f of g.files)if(drops.has(f.path))result[f.path]={
      paths:keep.map(row=>row.path), difference:versionDifference(f,keep)
    }
  }
  return result
})
const skipped=computed(()=>result.value?.skipped||review.value?.skipped||[])
const disabled=computed(()=>review.value?!review.value.items.length:mode.value==='block'?props.groups.some(g=>!g.cover.av):!ready.value.length)
const cta=computed(()=>review.value?'确认移入回收站 '+review.value.items.length+' 项':mode.value==='block'?(disabled.value?'包含无法识别的番号':'确认限制 '+props.groups.length+' 部'):mode.value==='subtitle'?'确认发送 '+ready.value.length+' 份':'预览清理 '+ready.value.length+' 项')
watch(mode,()=>{
  error.value=''
  block.value=false
  picked.value=rows.value.filter(f=>mode.value==='subtitle'?!f.subtitle:mode.value==='source'||f.versions===1).map(f=>f.key)
},{immediate:true})
onMounted(()=>{
  box.value.showModal()
  if(mode.value==='duplicates')proceed()
})
async function proceed(){
  if(busy.value||disabled.value)return
  busy.value='正在核对…'
  error.value=''
  try{
    if(mode.value==='block'){
      const r=await postJson('/api/library/organize',{action:'block',keys:props.groups.map(g=>g.key),confirm:true})
      emit('changed','已限制 '+r.count+' 个番号',false)
      box.value.close()
    }else if(mode.value==='subtitle'){
      const r=await postJson('/api/library/subtitles',{keys:ready.value.map(f=>f.key),confirm:true})
      const message=r.background?'已提交 '+r.submitted+' 份字幕请求，等待算力端回执。':'字幕已提交 '+r.submitted+' 份，失败 '+r.failed+' 份。'
      emit('changed',message,false,subtitleLink(r,ready.value))
      box.value.close()
    }else if(review.value){
      busy.value='正在逐项核验并回收…'
      result.value=await postJson('/api/library/commit',{token:review.value.token,confirm:true})
      emit('changed','已回收 '+result.value.done.length+' 项，跳过 '+result.value.skipped.length+' 项',true)
    }else{
      review.value=await postJson('/api/library/preview',{keys:ready.value.map(f=>f.key),mode:mode.value,
        versions:Object.fromEntries(props.groups.map(g=>[g.key,g.version])),block:block.value,suggested:props.suggested})
      box.value.querySelector('main').scrollTop=0
    }
  }catch(e){error.value=e.message}finally{busy.value=''}
}
</script>
<style scoped>
.retained{display:flex;flex-wrap:wrap;gap:4px 12px;padding:12px 14px;margin:12px 0;background:var(--mm-success-soft);border:1px solid var(--mm-success-border);border-radius:var(--mm-radius-md);font-size:14px}
.retained strong{color:var(--mm-success)}
.subtitle-summary{display:flex;flex-wrap:wrap;gap:6px 18px;align-items:center;padding:12px 14px;border:1px solid var(--mm-border);border-radius:var(--mm-radius-md);background:var(--mm-card-bg)}
.choices,.totals{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:8px;margin:14px 0}
.choices label,.totals span{padding:10px;border-radius:10px;border:1px solid var(--mm-border);display:flex;align-items:center;gap:6px}
.choices label:has(:checked){border-color:var(--mm-primary);background:var(--mm-primary-soft)}
.totals span{justify-content:space-between}
summary span{display:block;font-size:13px;padding:4px 0;overflow-wrap:anywhere}
label.record{display:flex;align-items:center;gap:10px}
.pick-all{display:block;margin-top:14px}
small{display:block;color:var(--mm-muted);font-size:13px;margin-top:4px}
</style>
