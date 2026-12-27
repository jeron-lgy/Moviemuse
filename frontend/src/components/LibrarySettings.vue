<template>
  <dialog ref="box" class="library-dialog settings" @close="emit('close')" @cancel="busy && $event.preventDefault()" aria-label="整理设置">
    <header><h2>整理设置</h2><button aria-label="关闭设置" :disabled="busy" @click="box.close()"><X :size="21"/></button></header>
    <main>
      <section>
        <h3>智能整理 · {{ data.strategy?.name || '请核对洗版策略' }}</h3>
        <p>与标准库选种和智能洗版共用优先级。{{ data.strategy?.resolution_first?'先比清晰度，再比版本。':'先比版本，再比清晰度。' }}外挂和生成字幕单独核对。</p>
        <ol class="tiers"><li v-for="(tier,i) in data.strategy?.order" :key="tier"><span>{{ i+1 }}</span>{{ tier }}</li></ol>
        <RouterLink to="/system?tab=strategy" @click="box.close()">前往订阅与洗版调整优先级 →</RouterLink>
        <p>同一番号自动勾选优先级较低的版本。同级同清晰度时{{ data.strategy?.name==='节省空间'?'优先保留较小文件':'优先保留较大文件' }}。不同版本的画面和字幕可能不同，确认后才移入回收站。</p>
        <p>做种原片和已核实的转码播放版分别保留。其他副本按优先级比较。分段、硬链接和任务实际引用的文件保持保护。仅同番号、没有文件路径的搜种或下载任务不占用其他版本。</p>
        <p>整理重复版本时，优先复用相同字幕。视频相同或时长相差不超过 1 秒时，独有字幕可另存为独立轨道。时长未知、差异较大或无法直接挂载时单独归档。确认清单会列出目标路径。</p>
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
      <BaseButton variant="primary" :disabled="busy" @click="save">{{ busy?'保存中…':'保存设置' }}</BaseButton></footer>
  </dialog>
</template>
<script setup>
import { onMounted, ref } from 'vue'
import { X } from '@lucide/vue'
import { postJson } from '../lib/api'
import { BaseButton,BaseSwitch } from './ui'
const props=defineProps({ data:Object })
const emit=defineEmits(['close','refresh'])
const box=ref(null), error=ref(''), busy=ref(false)
const automatic=ref(props.data.automatic)
onMounted(()=>box.value.showModal())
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
.saved{display:flex;align-items:center;gap:8px;justify-content:space-between;padding:6px 2px}
.tiers{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0;list-style:none}
.tiers li{padding:6px 9px;border-radius:8px;background:var(--mm-surface);font-weight:550}
.tiers li span{color:var(--mm-muted);margin-right:6px}
.settings a,.saved button{color:var(--mm-primary);flex:none;font-size:13px}
</style>
