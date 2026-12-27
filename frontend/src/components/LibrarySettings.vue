<template>
  <dialog ref="box" class="library-dialog settings" @close="emit('close')" @cancel="busy && $event.preventDefault()" aria-label="整理设置">
    <header><h2>整理设置</h2><button aria-label="关闭设置" :disabled="busy" @click="box.close()"><X :size="21"/></button></header>
    <main>
      <section>
        <h3>扫描范围 <small>已选 {{ selected.length }} 个目录</small></h3>
        <div class="tools"><BaseButton size="sm" @click="selected=[...scan.playback_dirs]">全部播放库</BaseButton>
          <BaseButton size="sm" @click="selected=[]">清空选择</BaseButton>
          <input v-model.trim="query" placeholder="查找目录" aria-label="查找目录"></div>
        <div class="folders">
          <div v-for="path in dirs" :key="path">
            <label><input type="checkbox" v-model="selected" :value="path">{{ path }}</label>
            <button @click="children(path)">下级目录</button>
          </div>
        </div>
        <p>跳过旧回收目录、下载与转码临时目录。更改范围后请重新扫描。</p>
      </section>
      <section>
        <h3>生成整理建议</h3>
        <div class="tools"><label v-for="(label,key) in prefs" :key="key"><input type="radio" v-model="pref" :value="key">{{ label }}</label></div>
        <p>相同大小的视频按完整 SHA-256 比对。保留做种、任务、分段与多重关联保护。建议只标记副本，仍需预览确认。</p>
      </section>
      <section>
        <h3>Jellyfin 删除联动</h3>
        <BaseSwitch :model-value="automatic" @update:model-value="automatic=$event" label="自动回收独立原片并移除 qB 种子"/>
        <p>每 5 分钟核实一次，连续确认播放文件与条目缺失后才处理唯一关联。移动或改名也可能触发。启用前缺失的记录仍需人工确认。</p>
        <p>已跟踪 {{ data.coverage.observed ?? '—' }} 条播放路径 · 历史转码 {{ data.coverage.history ?? '—' }} 条 · 独立原片 {{ data.coverage.linked ?? '—' }} 条</p>
        <p>回收站至少保留 7 天，到期后手动彻底删除。恢复时关联种子保持停止。</p>
      </section>
      <section>
        <h3>保留名单 <small>{{ data.remembered.length }}</small></h3>
        <p>同一组版本不再提示整理。新增、替换或减少版本后重新核对。</p>
        <div v-for="r in data.remembered" :key="r.key" class="saved">
          <span>{{ r.label }} · {{ r.count }} 版 · {{ r.valid ? '已保留' : '版本变化，已失效' }}</span>
          <button :disabled="busy" @click="forget(r)">移出名单</button>
        </div>
      </section>
    </main>
    <footer><span class="warn">{{ error }}</span><BaseButton :disabled="busy" @click="box.close()">取消</BaseButton>
      <BaseButton variant="primary" :disabled="busy || !selected.length || scan.status==='running'" @click="save">{{ busy?'保存中…':'保存设置' }}</BaseButton></footer>
  </dialog>
</template>
<script setup>
import { computed, onMounted, ref } from 'vue'
import { X } from '@lucide/vue'
import { api,postJson } from '../lib/api'
import { prefs } from '../lib/library.mjs'
import { BaseButton,BaseSwitch } from './ui'
const props=defineProps({ data:Object,scan:Object })
const emit=defineEmits(['close','refresh'])
const box=ref(null), error=ref(''), busy=ref(false)
const selected=ref([...props.scan.selected_scan_dirs]), extra=ref([]), query=ref('')
const automatic=ref(props.data.automatic), pref=ref(props.data.preference)
const dirs=computed(()=>[...new Set([...props.scan.selectable_scan_dirs,...extra.value,...selected.value])]
  .filter(s=>s.toLowerCase().includes(query.value.toLowerCase())).sort())
onMounted(()=>box.value.showModal())
async function children(path){
  try{
    const {paths}=await api('/api/scan/children?path='+encodeURIComponent(path))
    extra.value=[...new Set([...extra.value,...paths])]
    query.value=path
    error.value=paths.length?'':'没有可选的下级目录'
  }catch(e){ error.value=e.message }
}
async function forget(r){
  if(!confirm('移出保留名单并重新参与整理？\n'+r.label))return
  busy.value=true
  try{ await postJson('/api/library/organize',{action:'forget',keys:[r.key],confirm:true});emit('refresh') }
  catch(e){error.value=e.message}finally{busy.value=false}
}
async function save(){
  if(automatic.value && !props.data.automatic && !confirm('开启后，已验证的播放文件和 Jellyfin 条目持续缺失时，将自动备份并移除关联种子，回收独立原片。移动文件也可能触发。确认开启？'))return
  busy.value=true
  error.value=''
  try{
    if(JSON.stringify(selected.value)!==JSON.stringify(props.scan.selected_scan_dirs)){
      const form=new FormData()
      selected.value.forEach(p=>form.append('paths',p))
      const res=await api('/api/scan/selection',{method:'POST',body:form})
      if(res.selected_scan_dirs.length!==selected.value.length)throw Error('部分目录已不可用，请重新确认范围')
    }
    if(pref.value!==props.data.preference)await postJson('/api/library/organize',{action:'preference',value:pref.value,confirm:true})
    if(automatic.value!==props.data.automatic)await postJson('/api/library/automatic',{enabled:automatic.value,confirm:true})
    emit('refresh','设置已保存')
    box.value.close()
  }catch(e){ error.value=e.message;emit('refresh') }
  finally{busy.value=false}
}
</script>
<style scoped>
.settings section { padding:18px 0;border-bottom:1px solid var(--mm-border) }
.settings section:first-child {padding-top:0}
.settings h3 {font-size:16px;margin:0 0 12px;font-weight:650}
.settings p,.settings small {font-size:13px;line-height:1.65;margin-top:7px;color:var(--mm-muted)}
.settings label,.folders>div,.saved {display:flex;align-items:center;gap:8px}
.folders>div,.saved{justify-content:space-between;padding:6px 2px}
.folders{overflow:auto;max-height:190px;margin:10px 0}
.folders label{overflow-wrap:anywhere}
.folders button,.saved button{color:var(--mm-primary);flex:none;font-size:13px}
</style>
