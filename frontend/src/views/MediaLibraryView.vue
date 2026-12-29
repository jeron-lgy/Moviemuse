<template>
  <section class="media-hub">
    <PageHeader title="媒体库">
      <template #actions>
        <BaseButton :disabled="!!busy || !ready" @click="settingsOpen=true"><Settings2 :size="16"/>整理设置</BaseButton>
        <BaseButton :disabled="!!busy" @click="refresh(true)"><RefreshCw :size="15"/>同步媒体库</BaseButton>
        <BaseButton v-if="running" variant="danger" @click="cancelScan">终止扫描</BaseButton>
        <BaseButton v-else variant="primary" :disabled="!!busy || !ready" @click="runScan('incremental')"><ScanSearch :size="16"/>扫描媒体库</BaseButton>
      </template>
    </PageHeader>
    <nav class="hub-tabs" aria-label="媒体库功能">
      <button v-for="(label,id) in tabs" :key="id" :aria-pressed="tab===id" @click="tab=id">{{ label }}
        <b v-if="id!=='media' && records[id].length">{{ records[id].length }}</b>
      </button>
    </nav>
    <NoticeBanner v-if="failure" tone="error">{{ failure }}</NoticeBanner>
    <NoticeBanner v-if="notice">{{ notice }}
      <BaseButton v-if="taskRoute" size="sm" @click="navigate(taskRoute)">查看任务</BaseButton>
    </NoticeBanner>
    <NoticeBanner v-for="n in data.notes" :key="n" tone="error">{{ n }}</NoticeBanner>
    <template v-if="tab==='media'">
      <section class="scope-panel">
        <LibraryFolders ref="paths" :scan="scan" :locked="running||!!busy||!ready" @refresh="reloadSettings"/>
        <div class="hub-scope tools">
        <span>{{ scopeLabel }}</span>
        <button class="policy-link" :disabled="!ready" @click="settingsOpen=true"><WandSparkles :size="14"/>{{ data.strategy?.name || '整理策略' }} <ChevronDown :size="14"/></button>
        <span class="muted grow">{{ running?'扫描中 · '+scan.processed_files+' / '+scan.scan_total_files:scopeDirty?'目录已调整，需重新扫描':'最近扫描 '+date(scan.finished_at) }}</span>
        <button :disabled="!ready" @click="settingsOpen=true"><i :class="{on:data.automatic}"></i>自动回收 · {{ data.automatic?'已开':'已关' }}</button>
        <button v-if="!running" :disabled="!!busy || !ready" @click="runScan('full')">全量扫描</button>
        <button v-if="data.resident" @click="openMaintenance('')">播放关联核对</button>
        </div>
      </section>
      <div v-if="running" class="scan-progress">
        <progress max="1" :value="scan.progress"></progress>
        <small>{{ scan.current_path || '正在读取目录…' }}</small>
      </div>
      <NoticeBanner v-if="scan.error || scan.missing_dirs?.length" tone="error">{{ scan.error || '不可访问的目录 · '+scan.missing_dirs.join('、') }}</NoticeBanner>
      <div class="hub-stats">
        <button v-for="m in metrics" :key="m.name" :class="m.tone" @click="change(m.view,m.filter)">
          <span>{{ m.name }}<component :is="m.icon" :size="17"/></span>
          <strong>{{ ready?m.value.toLocaleString():'—' }}</strong><small>{{ m.unit }}</small>
        </button>
      </div>
      <div class="tools primary-row">
        <div class="segmented" aria-label="影片范围">
          <button v-for="(name,k) in scopes" :key="k" :aria-pressed="scope===k" @click="change(k)">{{ name }} <b>{{ counts[k] }}</b></button>
        </div>
        <div class="grow"></div>
        <BaseButton v-if="!chosen.size && ['duplicates','attention'].includes(scope)" variant="primary" :disabled="!organizable.length||!!busy||running" @click="suggest"><WandSparkles :size="16"/>整理筛选结果 {{ organizable.length }} 部</BaseButton>
        <div class="segmented">
          <button title="封面视图" aria-label="封面视图" :aria-pressed="!compare" @click="compare=false"><LayoutGrid :size="16"/>封面</button>
          <button title="版本对比" aria-label="版本对比" :aria-pressed="compare" @click="compare=true"><Columns2 :size="16"/>版本对比</button>
        </div>
      </div>
      <div class="tools hub-filters">
        <select v-model="filter" aria-label="状态筛选">
          <option value="">全部状态</option>
          <option v-if="reviewCount" value="review">智能整理待核对 · {{ reviewCount }}</option>
          <option v-if="preservedCount" value="preserved">智能整理已保护 · {{ preservedCount }}</option>
          <option v-for="(name,k) in filters" :value="k" :key="k">{{ name }}{{ kindCounts[k]!=null?' · '+kindCounts[k]:'' }}</option>
          <optgroup v-if="data.resident && scope==='all'" label="历史入库核对">
            <option v-for="(name,k) in auditFilters" :value="'audit-'+k" :key="k">{{ name }}</option>
          </optgroup>
        </select>
        <select v-model="folder" aria-label="目录筛选"><option value="">全部目录</option><option v-for="p in folders" :key="p" :value="p">{{ p }}</option></select>
        <select v-model="codec" aria-label="编码筛选"><option value="">全部编码</option><option v-for="c in codecs" :key="c">{{ c }}</option></select>
        <select v-model="order" aria-label="排序">
          <option value="date">最近入库</option><option value="code">按番号</option><option value="size">文件从大到小</option><option value="count">版本最多</option>
        </select>
        <label class="hub-search grow"><Search :size="16"/><input v-model.trim="query" type="search" placeholder="搜索番号、片名或路径" aria-label="搜索影片"/></label>
      </div>
      <template v-if="auditActive">
        <p v-if="audits.isFetching.value" class="muted">正在读取历史核对记录…</p>
        <NoticeBanner v-else-if="audits.error.value" tone="error">{{ audits.error.value.message }}</NoticeBanner>
        <p v-else class="muted">按已保存的历史核对结果筛选。<button @click="openMaintenance('')">重新核对</button></p>
        <details v-if="unmatched.length" class="unmatched" open>
          <summary>未匹配到当前文件的记录 · {{ unmatched.length }} 条，仅供核对</summary>
          <div v-for="row in unmatched" :key="row.id" class="tools">
            <strong>{{ row.id }}</strong><span class="grow">{{ row.presentation.note }}</span>
            <BaseButton size="sm" @click="openMaintenance(row.id)">核对关联</BaseButton>
          </div>
        </details>
      </template>
      <p v-if="filter==='pending'" class="muted">播放文件及 Jellyfin 条目已消失。可核对原片与种子，也可在详情选择忽略并保留。</p>
      <p v-if="scope==='duplicates' && filter!=='remembered' && validKeeps" class="muted">已隐藏保留名单中的 {{ validKeeps }} 组。<button @click="filter='remembered'">查看已保留版本</button></p>
    </template>
    <label v-else class="hub-search"><Search :size="16"/><input v-model.trim="recordQuery" type="search" aria-label="搜索记录" placeholder="搜索番号或路径"/></label>
    <div class="hub-pages tools">
      <span>{{ filtered.length?'第 '+(offset+1)+'–'+(offset+visible.length)+' '+unit+' / 共 '+filtered.length+' '+unit:'共 0 '+unit }}</span>
      <button :disabled="page<=1" aria-label="上一页" @click="page--"><ChevronLeft :size="17"/></button>
      <span>{{ page }} / {{ pages }}</span>
      <button :disabled="page>=pages" aria-label="下一页" @click="page++"><ChevronRight :size="17"/></button>
      <template v-if="tab==='media'">
        <span>已选 <b>{{ chosen.size }}</b> 部</span><span class="grow"></span>
        <button :disabled="!visible.length" @click="choose(visible)">全选本页 ({{ visible.length }})</button>
        <button :disabled="!visible.length" @click="visible.forEach(toggle)">反选本页</button>
        <button :disabled="!filtered.length" @click="choose(filtered)">全选当前筛选 ({{ filtered.length }})</button>
      </template>
    </div>
    <p v-if="busy" class="empty" role="status">{{ busy }}</p>
    <p v-else-if="!visible.length" class="empty">{{ unmatched.length ? '当前筛选没有可操作的文件。' : empty }}</p>
    <template v-else-if="tab==='media'">
      <div v-if="compare" class="compare-list">
        <LibraryVersions v-for="g in visible" :key="g.key" :group="g" :selected="chosen.has(g.key)" :decision="decisions[g.key]"
          :planned="!!decisions[g.key]" :advice="advice[g.key]" @select="toggle(g)" @decide="setDecision(g,$event)" @remember="remember(g)" @details="openDetails(g)"/>
      </div>
      <div v-else class="cover-grid">
        <article class="media-tile" v-for="g in visible" :key="g.key" :class="{selected:chosen.has(g.key)}">
          <SubscriptionMovieCard variant="compact" :item="{id:g.code, title:g.title,date:g.date?.slice(0,10)||'—'}" :show-actors="false"
            :cover-url="coverUrl(g)" :cover-placeholder="g.pending?'播放版已移除':'暂无封面'" @detail="openDetails(g)">
            <template #actions>
              <BaseButton size="sm" @click="openDetails(g)">查看详情</BaseButton>
              <BaseButton v-if="g.duplicate" size="sm" variant="primary" @click="showVersions(g)">对比版本</BaseButton>
            </template>
            <template #status>
              <div class="tools brief-tags">
                <span class="chip" v-for="tag in features(g.cover).slice(0,3)" :key="tag">{{ tag }}</span>
              </div>
              <div class="tools tile-status">
                <strong :class="g.attention?'warn':g.duplicate?'amber':'green'">{{ decisions[g.key]?.length?'待回收 '+decisions[g.key].length+' 版':advice[g.key]?.review?'建议核对':g.status }}</strong>
                <span v-if="!g.pending">{{ g.cover.previous_versions?.length?'历史 '+g.cover.previous_versions.length+' 版 · ':'' }}{{ size(g.bytes) }}</span>
              </div>
            </template>
          </SubscriptionMovieCard>
          <label class="tile-check"><input type="checkbox" :aria-label="'选择 '+g.code" :checked="chosen.has(g.key)" @change="toggle(g)"/></label>
          <button v-if="g.duplicate" class="number" @click="showVersions(g)">{{ g.files.length }} 版本</button>
        </article>
      </div>
    </template>
    <div v-else class="hub-records">
      <p class="muted" v-if="tab==='trash'">回收不会立即释放空间。满 7 天后可手动彻底删除。含种子的恢复会自动校验，完成后保持停止。</p>
      <p class="muted" v-if="tab==='blocks'">已按番号限制新订阅、自动下载与洗版。解除限制不会立即发起下载。</p>
      <article v-for="(r,i) in visible" :key="r.key||i" class="record tools">
        <div class="grow">
          <strong>{{ tab==='events'?(events[r.action]||r.action)+' · '+(prefs[r.label]||r.label):r.av||r.path }}</strong>
          <p>{{ date(r.at||r.created) }} {{ r.automatic?'· Jellyfin 自动回收':'' }} {{ r.seed||r.hash?'· 涉及种子':'' }}</p>
          <p v-if="r.verification" role="status">
            <strong :class="r.verification.phase==='verified'?'green':r.verification.running?'':'amber'">{{ r.verification.message }}</strong>
            <span v-if="r.verification.running"> · 可以离开页面</span>
            <span v-else-if="r.state==='verifying'"> · 已保留文件和种子备份</span>
          </p>
          <p v-else-if="tab==='events' && r.action==='restored' && r.seed">旧记录未保存校验结果。如仍显示 0%，请在 qB 核对原路径和种子。</p>
          <details v-if="r.verification && r.path">
            <summary>原位置与种子</summary>
            <p>{{ r.path }}</p><p v-if="r.hash">qB · {{ r.hash }}</p>
          </details>
          <p v-else-if="r.path">{{ r.path }}</p>
          <LibraryHistory :versions="r.previous_versions"/>
          <template v-if="tab==='trash'">
            <p v-if="!r.verification">{{ r.state==='recycled'?date(r.purge_at)+' 后可彻底删除':'操作未完成，请复核' }} {{ r.missing?'· 外部已移除播放版':'' }}</p>
            <details><summary>{{ r.files.length }} 个文件</summary><p v-for="f in r.files" :key="f.path">{{ f.role }} · {{ size(f.size) }} · {{ f.path }}</p></details>
            <details v-if="r.subtitles?.length"><summary>字幕保留清单 · {{ r.subtitles.length }} 份</summary><p v-for="op in r.subtitles" :key="op.source">{{ op.source }} → {{ op.target }}</p></details>
          </template>
        </div>
        <template v-if="tab==='trash'">
          <template v-if="r.state==='verifying'">
            <BaseButton v-if="r.verification?.retry" :disabled="!!busy" @click="manage('recheck',r)">
              {{ r.verification.phase==='failed'?'重新校验':'重新核对' }}
            </BaseButton>
            <span v-else-if="r.verification?.running" class="chip">{{ r.verification.phase==='waiting'?'等待 qB':r.verification.phase==='checking'?'校验中':'待校验' }}</span>
          </template>
          <template v-else>
            <BaseButton v-if="r.state!=='purging'" :disabled="!!busy" @click="manage('restore',r,restorePrompt(r))">恢复</BaseButton>
            <BaseButton variant="danger" :disabled="!!busy || !['recycled','purging'].includes(r.state) || now<r.purge_at" @click="manage('purge',r,'彻底删除回收文件和种子备份？此操作无法撤销。')">彻底删除</BaseButton>
          </template>
        </template>
        <BaseButton v-if="tab==='blocks'" @click="manage('unblock',r,'解除下载限制？')">解除限制</BaseButton>
      </article>
    </div>
    <div class="tools hub-end" v-if="pages>1"><BaseButton :disabled="page===1" @click="jump(-1)">上一页</BaseButton>{{ page }} / {{ pages }}<BaseButton :disabled="page>=pages" @click="jump(1)">下一页</BaseButton></div>
    <aside v-if="tab==='media' && (chosen.size||reviewCount||preservedCount||Object.keys(decisions).length)" class="tray" aria-label="批量操作">
      <div class="tray-stats tools" aria-live="polite">
        <strong>已选 {{ chosen.size }} 部</strong>
        <span v-if="hidden" class="amber">筛选外 {{ hidden }} 部</span>
        <span v-if="plannedCount" class="green">保留 <b>{{ plannedCount-dropRows.length }}</b> 版</span>
        <span v-else-if="chosen.size">涉及 {{ selectedFiles }} 份</span>
        <span v-if="dropRows.length" class="amber">待回收 <b>{{ dropRows.length }}</b> 版 · {{ size(dropBytes) }}</span>
        <button v-if="preservedCount" class="review-link" @click="showReview('preserved')">已保护 {{ preservedCount }} 部 <ChevronRight :size="14"/></button>
        <button v-if="reviewCount" class="review-link" @click="showReview('review')">需核对 {{ reviewCount }} 部 <ChevronRight :size="14"/></button>
        <span class="grow"></span>
        <button v-if="chosen.size" @click="change('selected')">查看已选</button>
        <button @click="clear">{{ chosen.size?'清空选择':'清除整理标记' }}</button>
      </div>
      <div v-if="chosen.size" class="tools actions">
        <BaseButton v-if="organizable.length" size="sm" :disabled="!!busy||running" @click="suggest"><WandSparkles :size="15"/>整理已选 {{ organizable.length }} 部</BaseButton>
        <BaseButton size="sm" :disabled="!!busy" @click="act('subtitle')">生成字幕</BaseButton>
        <BaseButton size="sm" :disabled="!!busy" @click="act('block')">不再下载</BaseButton>
        <span class="grow"></span>
        <BaseButton v-if="!dropRows.length" :disabled="!!busy" @click="act(selected.every(g=>g.pending)?'all':'playback')">清理影片 <ChevronRight :size="15"/></BaseButton>
        <template v-else>
          <small>仅处理已勾选版本 · 下一步确认</small>
          <BaseButton :disabled="!!busy" variant="primary" @click="act('duplicates')"><Archive :size="16"/>移入回收站 {{ dropRows.length }} 份</BaseButton>
        </template>
      </div>
    </aside>
    <dialog class="library-dialog" ref="detailBox" @close="detail=null" aria-label="影片详情">
      <template v-if="detail">
        <header><h2>{{ detail.code }} · {{ detail.status }}</h2><button aria-label="关闭详情" @click="detailBox.close()"><X :size="20"/></button></header>
        <main>
          <h3>{{ detail.title }}</h3>
          <p v-if="detailTask">
            <BaseButton size="sm" @click="navigate(taskLink(detailTask))">{{ detailTask.standard_phase==='held' ? '核对任务' : '查看任务' }}</BaseButton>
            {{ detailTask.standard_phase==='held' ? detailTask.download_message : detailTask.presentation?.note }}
          </p>
          <section v-for="f in detail.files" :key="f.key" class="record">
            <strong>{{ filename(f.path) }} · {{ size(f.size) }}</strong>
            <p v-if="f.upgrade_state==='switching'">正在核对新版与订阅记录，确认前暂停清理。</p>
            <p v-else-if="f.upgrade_state==='processing'">新版处理中，当前版仍可播放。</p>
            <p v-if="f.recovering"><button class="review-link" @click="showRecovery(f)">查看种子恢复进度</button></p>
            <p>{{ features(f).join(' · ') }}</p>
            <p v-if="f.metadata?.conflict" class="warn">{{ f.metadata.conflict }}，请核对影片归属。</p>
            <p v-else-if="f.metadata?.missing?.length" class="muted">资料待补 · {{ f.metadata.missing.join('、') }}，不影响视频处理</p>
            <details v-if="f.ids.length && f.metadata?.title && f.metadata.title!==f.name">
              <summary>本地资料与 Jellyfin 标题不同</summary>
              <p>本地 NFO · {{ f.metadata.title }}</p>
              <p>Jellyfin · {{ f.name }}</p>
              <p>译名或手工修改可能不同。若已更正资料但标题仍旧，可在 Jellyfin 单独刷新本片元数据。</p>
            </details>
            <p v-if="f.source_recycled" class="current-edition">
              <strong>原片已回收</strong> · 播放版仍可用
              <button class="review-link" @click="showRecovery(f)">查看回收记录</button>
            </p>
            <p v-else-if="f.blocked && f.reason" class="warn">{{ f.reason }}</p>
            <p v-else-if="f.current_version" class="current-edition"><strong>当前来源</strong> · {{ [editionName(f.current_version),seedLabel(f.current_version.seed_state)].filter(Boolean).join(' · ') }}
              <span v-if="f.reason"> · {{ f.reason }}</span>
            </p>
            <p v-else-if="f.binding">{{ f.binding }} · {{ f.reason || '已关联' }}</p>
            <LibraryHistory :versions="f.previous_versions" @task="navigate(taskLink({standard_task_id:$event}))"/>
            <details v-if="f.current_version" class="source-info">
              <summary>当前版路径与任务</summary>
              <p>播放版 · {{ f.path }}</p>
              <p>{{ f.original?'独立原片':'记录的原片' }} · {{ f.original || f.current_version.source }}</p>
              <p>qB · {{ f.current_version.hash }}</p>
              <p v-if="f.current_version.task">任务 · {{ f.current_version.task }}</p>
              <p v-if="f.history && f.history!==f.original">历史输入（仅供核对） · {{ f.history }}</p>
              <p v-if="f.sha256">SHA-256 · {{ f.sha256 }}</p>
            </details>
            <template v-else>
              <p>{{ f.path }}</p>
              <p v-if="f.original">独立原片 · {{ f.original }}</p>
              <p v-if="f.history && f.history!==f.original">历史输入（仅供核对） · {{ f.history }}</p>
              <p v-if="f.hash">qB · {{ f.hash }}</p>
              <p v-if="f.sha256">SHA-256 · {{ f.sha256 }}</p>
            </template>
            <p v-for="p in f.links" :key="p">同一文件 · {{ p }}</p>
            <BaseButton v-if="f.pending" @click="manage('dismiss',f,'忽略此次记录，保留原片和种子？')">忽略并保留</BaseButton>
          </section>
        </main>
        <footer>
          <BaseButton v-if="data.resident && detail.cover.av" @click="washNumber=detail.cover.av">洗版</BaseButton>
          <BaseButton v-if="data.resident && detail.cover.av" @click="openMaintenance(detail.cover.av)">核对播放关联</BaseButton>
          <BaseButton v-if="(detailTask && !detailTask.editionOnly) || (detail.files.some(f=>f.subscribed) && detail.cover.av)" @click="navigate({path:'/subscriptions', query:{q:detailTask?.id || detail.cover.av}})">查看订阅</BaseButton>
          <BaseButton v-if="detail.duplicate" @click="showVersions(detail)">版本对比</BaseButton>
          <BaseButton variant="primary" @click="toggle(detail);detailBox.close()">{{ chosen.has(detail.key)?'取消选择':'选择影片' }}</BaseButton>
        </footer>
      </template>
    </dialog>
    <WashDialog v-if="washNumber" :av="washNumber" @close="washNumber=''" @changed="refreshReview"
      @tasks="id => navigate(taskLink({id}))" />
    <LibraryAction v-if="action" v-bind="action" @close="action=null" @changed="changed"/>
    <LibrarySettings v-if="settingsOpen" :data="data" @close="settingsOpen=false" @refresh="reloadSettings"/>
    <MaintenanceReview v-if="maintenance!==null" :initial-search="maintenance" :initial-tier="initialTier" @close="closeMaintenance" @refresh="refreshReview"/>
  </section>
</template>

<script setup>
import { computed, ref, watch, onMounted, onBeforeUnmount, nextTick, defineAsyncComponent, shallowRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { auditFilters, auditMatches, findFilm, filmTask } from '../lib/filmNavigation.mjs'
import { taskLink } from '../lib/taskLinks.mjs'
import { Settings2, RefreshCw, ScanSearch, Archive, ChevronDown, ChevronLeft, ChevronRight, Search, X, WandSparkles, LayoutGrid, Columns2, Film, Layers3, Files, CircleAlert } from '@lucide/vue'
import { BaseButton, PageHeader, NoticeBanner } from '../components/ui'
import SubscriptionMovieCard from '../components/SubscriptionMovieCard.vue'
import WashDialog from '../components/WashDialog.vue'
import LibraryAction from '../components/LibraryAction.vue'
import LibraryHistory from '../components/LibraryHistory.vue'
import LibraryFolders from '../components/LibraryFolders.vue'
import LibrarySettings from '../components/LibrarySettings.vue'
import LibraryVersions from '../components/LibraryVersions.vue'
import { prefs,kinds,events,size,date,filename,features,editionName,seedLabel,restorePrompt,workList,byStatus,validPlan,targets } from '../lib/library.mjs'
import { api,postJson } from '../lib/api'
const MaintenanceReview=defineAsyncComponent(()=>import('../components/MaintenanceReview.vue'))
const route=useRoute(), router=useRouter()
const washNumber=ref('')
const tabs={media:'影片管理',trash:'回收站',blocks:'不再下载',events:'操作记录'}
const scopes={all:'全部影片',duplicates:'重复版本',attention:'待处理',selected:'已选择'}
const filters={...kinds,pending:'播放版已移除',conflict:'关联待核对',empty:'空文件',local:'仅本地文件',remembered:'已保留多版',scan:'本地扫描',changed:'本次新增或变更',seeding:'做种路径',hardlink:'硬链接',history:'有转码记录',original:'已关联独立原片',standard:'标准库',watched:'已看',unseen:'未看',favorite:'收藏',nosub:'未识别字幕',busy:'任务占用'}
const saved=window.history.state?.libraryFilters
const tab=ref('media'), scope=ref(saved?.scope || (route.query.view==='duplicates'?'duplicates':'all')), compare=ref(saved?.compare ?? scope.value==='duplicates')
const query=ref(saved?.query || ''), recordQuery=ref(''), filter=ref(saved?.filter || ''), codec=ref(saved?.codec || ''), folder=ref(saved?.folder || ''), order=ref(saved?.order || (compare.value?'code':'date'))
const page=ref(1), ready=ref(false), failure=ref(''), notice=ref(''), busy=ref(''), now=ref(Date.now()/1000)
const data=shallowRef({items:[],blocks:[],trash:[],events:[],remembered:[],notes:[],coverage:{}})
const scan=shallowRef({selected_scan_dirs:[],selectable_scan_dirs:[],playback_dirs:[]})
const paths=ref(null),settingsOpen=ref(false), detailBox=ref(null),detail=shallowRef(null),maintenance=ref(null),action=shallowRef(null)
const chosen=ref(new Set()), decisions=ref({}), advice=ref({})
const taskRoute=ref(null)
watch(notice, value=>{if(!value)taskRoute.value=null})
const reviewCount=computed(()=>Object.values(advice.value).filter(a=>a.review).length)
const preservedCount=computed(()=>Object.values(advice.value).filter(a=>a.preserved).length)
const works=computed(()=>workList(data.value,scan.value))
const initialTier=ref('')
const cache=useQueryClient()
const auditKey=computed(()=>filter.value.startsWith('audit-') ? filter.value.slice(6) : '')
const auditActive=computed(()=>tab.value==='media' && scope.value==='all' && Object.hasOwn(auditFilters,auditKey.value))
const audits=useQuery({
  queryKey:['subscriptions','av'], queryFn:()=>api('/api/subscriptions/av'),
  enabled:computed(()=>auditActive.value || !!(data.value.resident && detail.value?.files.some(f=>f.metadata || f.subscribed || f.standard))),
  staleTime:60000
})
const detailTask=computed(()=>filmTask(detail.value,data.value.items,audits.data.value?.subscriptions || []))
const auditResult=computed(()=>auditActive.value ? auditMatches(works.value, audits.data.value?.subscriptions || [], auditKey.value) : null)
const unmatched=computed(()=>(auditResult.value?.missing || []).filter(r=>[r.id,r.title,r.jellyfin_path].join(' ').toLowerCase().includes(query.value.toLowerCase())))
const records=computed(()=>({trash:data.value.trash,blocks:data.value.blocks,events:data.value.events}))
const selected=computed(()=>works.value.filter(g=>chosen.value.has(g.key)))
const selectedFiles=computed(()=>selected.value.reduce((s,g)=>s+g.files.length,0))
const plannedCount=computed(()=>selected.value.reduce((s,g)=>s+(decisions.value[g.key]?g.files.length:0),0))
const dropRows=computed(()=>targets(selected.value,'duplicates',decisions.value))
const dropBytes=computed(()=>dropRows.value.reduce((s,f)=>s+f.size,0))
const hidden=computed(()=>chosen.value.size-filtered.value.filter(g=>chosen.value.has(g.key)).length)
const validKeeps=computed(()=>data.value.remembered.filter(r=>r.valid).length)
const counts=computed(()=>({all:works.value.length,duplicates:works.value.filter(g=>g.duplicate&&!g.remembered).length,attention:works.value.filter(g=>g.attention).length,selected:chosen.value.size}))
const kindCounts=computed(()=>Object.fromEntries(Object.keys(kinds).map(k=>[k,works.value.filter(g=>!g.remembered&&g.kinds.includes(k)).length])))
const metrics=computed(()=>[
  {name:'扫描视频',value:scan.value.total_files || 0,unit:'份',view:'all',filter:'scan',icon:Film},
  {name:'重复分组',value:counts.value.duplicates,unit:'组',view:'duplicates',icon:Layers3},
  {name:'完全重复',value:kindCounts.value.exact,unit:'组',view:'duplicates',filter:'exact',tone:'amber',icon:Files},
  {name:'待处理',value:counts.value.attention,unit:'部',view:'attention',tone:'accent',icon:CircleAlert}
])
const codecs=computed(()=>[...new Set(data.value.items.map(f=>f.codec?.toUpperCase()).filter(Boolean))].sort())
const folders=computed(()=>[...new Set([...scan.value.selected_scan_dirs,...scan.value.playback_dirs])])
const sameDirs=(a,b)=>a.length===b.length&&a.every(d=>b.includes(d))
const scopeLabel=computed(()=>!scan.value.selected_scan_dirs.length?'选择扫描目录':(sameDirs(scan.value.selected_scan_dirs,scan.value.playback_dirs)?'全部播放库':'自定义范围')+' · '+scan.value.selected_scan_dirs.length+' 个目录')
const scopeDirty=computed(()=>!sameDirs(scan.value.selected_scan_dirs,scan.value.scanned_dirs||[]))
const running=computed(()=>scan.value.status==='running')
const filtered=computed(()=>{
  if(tab.value!=='media')return records.value[tab.value].filter(r=>!recordQuery.value||[r.av,r.label,r.path,events[r.action]].join(' ').toLowerCase().includes(recordQuery.value.toLowerCase()))
  const rows=works.value.filter(g=>{
    if(scope.value==='selected'&&!chosen.value.has(g.key))return false
    if(scope.value==='duplicates'&&g.remembered&&filter.value!=='remembered')return false
    if(scope.value==='duplicates'&&!g.duplicate || scope.value==='attention'&&!g.attention)return false
    if(auditActive.value){
      if(!auditResult.value.linked.has(g.key))return false
    }else if(['review','preserved'].includes(filter.value) ? !advice.value[g.key]?.[filter.value] : !byStatus(g,filter.value))return false
    if(!g.text.includes(query.value.toLowerCase()))return false
    return g.files.some(f=>(!codec.value||f.codec?.toUpperCase()===codec.value)&&(!folder.value||[f.path,...f.links].some(p=>p.startsWith(folder.value+'/')||p.startsWith(folder.value+'\\'))))
  })
  return rows.sort((a,b)=>(order.value==='size'?b.bytes-a.bytes:order.value==='count'?b.files.length-a.files.length:order.value==='date'?b.date.localeCompare(a.date):0)||a.code.localeCompare(b.code))
})
const limit=computed(()=>tab.value!=='media'||compare.value?20:40)
const unit=computed(()=>tab.value!=='media'?'条':scope.value==='duplicates'?'组':'部')
const pages=computed(()=>Math.max(1,Math.ceil(filtered.value.length/limit.value)))
const offset=computed(()=>(page.value-1)*limit.value)
const visible=computed(()=>filtered.value.slice(offset.value,offset.value+limit.value))
const empty=computed(()=>tab.value!=='media'?'暂无符合条件的记录':!ready.value?'正在读取媒体库…':!works.value.length?'选择扫描目录或同步 Jellyfin 后，在此查看影片。':scope.value==='selected'?'尚未选择影片':scope.value==='attention'?'没有符合条件的待处理影片':'没有符合条件的影片')
watch([tab,query,recordQuery,filter,codec,folder,order,compare],()=>{page.value=1},{flush:'sync'})
watch(reviewCount,n=>{if(!n && filter.value==='review')filter.value=''})
watch(preservedCount,n=>{if(!n && filter.value==='preserved')filter.value=''})
watch(tab,()=>{recordQuery.value='';notice.value=''})
watch(pages,n=>{page.value=Math.min(page.value,n)})
watch(()=>route.query.view,v=>{if(v==='duplicates'&&scope.value!=='duplicates')change('duplicates');else if(!v&&scope.value==='duplicates')change('all')})
function jump(step){page.value+=step;document.querySelector('.hub-pages')?.scrollIntoView({block:'start'})}
function change(id,status=''){
  tab.value='media'
  scope.value=id
  filter.value=status
  query.value=codec.value=folder.value=''
  if(id!=='selected')compare.value=id==='duplicates'
  order.value=compare.value?'code':'date'
  page.value=1
  if((id==='duplicates')!== (route.query.view==='duplicates'))router.replace({path:'/library',query:id==='duplicates'?{view:id}:{}})
}
function choose(rows){for(const g of rows)chosen.value.add(g.key)}
function toggle(g){
  if(chosen.value.delete(g.key)){delete decisions.value[g.key];delete advice.value[g.key]}
  else chosen.value.add(g.key)
}
function clear(){
  chosen.value.clear()
  decisions.value={}
  advice.value={}
  notice.value=''
  if(scope.value==='selected')change('all')
  if(['review','preserved'].includes(filter.value))filter.value=''
}
function setDecision(g,drop){
  if(drop.length)choose([g])
  else chosen.value.delete(g.key)
  decisions.value[g.key]=drop
  delete advice.value[g.key]
}
function showReview(status){
  change('all',status)
  compare.value=true
  nextTick(()=>document.querySelector('.hub-pages')?.scrollIntoView({block:'start'}))
}
const organizable=computed(()=>(chosen.value.size?selected.value:filtered.value).filter(g=>(g.duplicate||g.attention)&&!g.remembered))
async function suggest(){
  const onlySelected=chosen.value.size>0
  const rows=organizable.value
  if(!rows.length){notice.value='当前范围没有需要整理的影片。';return}
  await run('正在核对版本、字幕和保护条件…',async()=>{
    const request=Object.fromEntries(rows.map(g=>[g.key,g.version]))
    const result=await postJson('/api/library/suggest',{versions:request})
    let reviewed=0,marked=0,manual=0,preserved=0
    if(rows.some(g=>!validPlan(g,result.plans?.[g.key])))throw Error('整理结果与当前文件不一致，请同步媒体库后重试。')
    data.value={...data.value,strategy:result.strategy}
    for(const key of Object.keys(advice.value)){
      if(decisions.value[key])chosen.value.delete(key)
      delete decisions.value[key]
    }
    advice.value={}
    for(const g of rows){
      if(decisions.value[g.key]&&!advice.value[g.key]){manual++;continue}
      const plan=result.plans[g.key]
      advice.value[g.key]=plan
      if(plan.review)reviewed++
      if(plan.preserved)preserved++
      if(plan.drop.length){
        decisions.value[g.key]=plan.drop
        choose([g])
        marked+=plan.drop.length
      }else chosen.value.delete(g.key)
    }
    if(onlySelected && marked && !hidden.value)change('selected')
    compare.value=true
    page.value=1
    notice.value=result.strategy.name+' · 已勾选 '+marked+' 份待回收，'+preserved+' 部已保护，'+reviewed+' 部需核对。'+(manual?'保留 '+manual+' 部手动选择。':'')+'尚未移动任何文件。'
    await nextTick()
    document.querySelector('.primary-row')?.scrollIntoView({block:'start'})
  })
}
function coverUrl(g){
  if(g.pending)return ''
  const tag=g.cover.poster_tag
  return '/api/library/cover/'+g.cover.key+(tag?'?v='+encodeURIComponent(tag):'')
}
function openDetails(g){detail.value=g;detailBox.value.showModal()}
function showRecovery(file){
  detailBox.value.close()
  tab.value='trash'
  nextTick(()=>{recordQuery.value=file.av})
}
function openMaintenance(av,tier=''){
  detailBox.value?.close()
  initialTier.value=tier
  maintenance.value=av
}
function closeMaintenance(){
  maintenance.value=null
  if(route.query.review)router.replace({path:'/library'})
}
function refreshReview(){
  cache.invalidateQueries({queryKey:['subscriptions','av'],refetchType:'none'})
  return refresh(true)
}
function followLink(){
  if(!ready.value || disposed)return
  const {review,av,film,play}=route.query
  if(typeof review==='string' && /^(1|[A-E])$/.test(review)){
    openMaintenance(typeof av==='string'?av:'',review==='1'?'':review)
  }else if(typeof film==='string' && film){
    const group=findFilm(works.value,film,typeof play==='string'?play:'',data.value.items)
    if(group)openDetails(group)
    else{
      query.value=film
      notice.value='未找到唯一匹配的播放记录，请同步媒体库或核对播放关联。'
    }
  }
}
watch([()=>route.query.film,()=>route.query.play,()=>route.query.review,()=>route.query.av],followLink)
function showVersions(g){
  detailBox.value?.close()
  change('duplicates',g.remembered?'remembered':'')
  query.value=g.code
  const index=filtered.value.findIndex(r=>r.key===g.key)
  if(index>=0)page.value=Math.floor(index/limit.value)+1
  nextTick(()=>document.querySelector('.hub-pages')?.scrollIntoView({block:'start'}))
}
function act(initial){
  if(!selected.value.length||busy.value)return
  const groups=initial==='duplicates'?selected.value.filter(g=>decisions.value[g.key]?.length):selected.value
  const inView=new Set(filtered.value.map(g=>g.key))
  const suggested=initial==='duplicates'?groups.filter(g=>advice.value[g.key]).map(g=>g.key):[]
  action.value={initial,groups,hidden:groups.filter(g=>!inView.has(g.key)).length,decisions:{...decisions.value},suggested}
}
async function run(label,fn){
  if(busy.value)return
  failure.value=notice.value=''
  busy.value=label
  try{await fn()}catch(e){failure.value=e.message}finally{busy.value=''}
}
function remember(g){
  if(!confirm(g.remembered?'移出保留名单并重新参与整理？':'保留 '+g.code+' 的全部版本，并记住本次选择？文件变化后将重新核对。'))return
  return run('正在保存保留名单…',async()=>{
    await postJson('/api/library/organize',{action:g.remembered?'forget':'remember',keys:[g.key],versions:{[g.key]:g.version},confirm:true})
    if(chosen.value.has(g.key))toggle(g)
    await load(false)
  })
}
function manage(op,row,message){
  if(op!=='recheck' && !confirm(message+'\n'+(row.path||row.av)))return
  return run('正在核实记录…',async()=>{
    const r=await postJson('/api/library/manage',{action:op,key:row.key||row.av,origin:row.origin,confirm:true})
    detailBox.value?.close()
    await load(false)
    notice.value=r.verification?.running ? (r.warning||'') : [r.verification?.message,r.warning].filter(Boolean).join(' · ') || '操作完成'
  })
}
let timer,clock,recoveryTimer,disposed=false
function pollRecovery(){
  clearTimeout(recoveryTimer)
  if(disposed || !data.value.trash.some(r=>r.verification?.running))return
  recoveryTimer=setTimeout(async()=>{
    if(busy.value || action.value)return pollRecovery()
    const prior=data.value.trash
    try{
      const updates=await api('/api/library/recoveries')
      if(disposed || prior!==data.value.trash || busy.value)return
      const settled=prior.filter(r=>r.verification?.running && !updates[r.key])
      if(settled.length){
        await load(false,true)
        if(tab.value==='trash'){
          const verified=settled.filter(r=>data.value.events.some(event=>
            event.record_key===r.key && event.action==='restored' && event.verification?.phase==='verified'))
          if(verified.length)notice.value=verified.length+' 颗种子已校验并保持停止，可在操作记录查看'
        }
      }else{
        data.value={...data.value,trash:prior.map(r=>updates[r.key]?{...r,verification:updates[r.key]}:r)}
        if(tab.value==='trash' && prior.some(r=>r.verification?.running && !updates[r.key]?.running))notice.value=''
      }
    }catch(e){if(!disposed)failure.value='暂时无法读取校验进度，稍后自动重试。'}
    finally{pollRecovery()}
  },4000)
}
function poll(){
  clearTimeout(timer)
  if(!running.value||disposed)return
  timer=setTimeout(async()=>{
    if(busy.value)return poll()
    try{
      scan.value=await api('/api/scan?compact=true')
      if(!running.value)await refresh(false)
    }catch(e){failure.value=e.message}
    poll()
  },2800)
}
async function load(refresh,background=false){
  const prior=new Map(works.value.map(g=>[g.key,g]))
  const [s,d]=await Promise.all([api('/api/scan?compact=true'),api('/api/library'+(refresh?'?refresh=true':''))])
  scan.value=s
  data.value=d
  const current=new Map(works.value.map(g=>[g.key,g]))
  for(const key of Object.keys(advice.value)){
    if(background && current.has(key) && prior.get(key)?.version===current.get(key).version)continue
    delete decisions.value[key]
    delete advice.value[key]
  }
  let removed=0
  for(const key of chosen.value){
    if(!current.has(key)||prior.get(key)?.version!==current.get(key).version||prior.get(key)?.remembered!==current.get(key).remembered){
      toggle({key});removed++
    }
  }
  if(removed)notice.value=removed+' 部影片发生变化，已取消对应选择。'
  ready.value=true
  poll()
  pollRecovery()
}
function refresh(force=false){
  if(force && auditActive.value)audits.refetch()
  return run('正在同步扫描结果、播放库和种子…',()=>load(force))}
function reloadSettings(message){return run('正在更新设置…',async()=>{await load(false);notice.value=message||''})}
function navigate(target){
  const libraryFilters={scope:scope.value, compare:compare.value, query:query.value, filter:filter.value,
    codec:codec.value, folder:folder.value, order:order.value, page:page.value,
    detail:detail.value && {key:detail.value.key,version:detail.value.version}}
  window.history.replaceState({...window.history.state,libraryFilters},'')
  router.push(target)
}
function changed(message,reload,tasks=null){
  clear()
  return run('正在更新媒体库…',async()=>{await load(reload);notice.value=message;taskRoute.value=tasks})
}
function runScan(mode){
  if(!scan.value.selected_scan_dirs.length){paths.value?.open();return}
  return run('正在启动扫描…',async()=>{
    const body=new FormData()
    body.set('mode',mode)
    scan.value.selected_scan_dirs.forEach(p=>body.append('paths',p))
    await api('/api/scan/run',{method:'POST',body})
    scan.value={...scan.value,status:'running',processed_files:0,scan_total_files:0,progress:0,current_path:''}
    poll()
  })
}
function cancelScan(){
  if(!confirm('终止本次扫描并保留上一次结果？'))return
  return run('正在终止扫描…',async()=>{await api('/api/scan/cancel',{method:'POST'});await load(false)})
}
onMounted(async()=>{
  clock=setInterval(()=>{now.value=Date.now()/1000},30000)
  await refresh(false)
  if(saved){
    page.value=Math.min(saved.page,pages.value)
    const previous=saved.detail && works.value.find(g=>g.key===saved.detail.key && g.version===saved.detail.version)
    if(previous)openDetails(previous)
  }else if(route.query.film || route.query.review)followLink()
  else if(route.query.item){
    choose(works.value.filter(g=>g.files.some(f=>f.ids.includes(route.query.item))))
    change('selected')
  }else if(route.query.scan&&sessionStorage.reviewPaths){
    try{
      const paths=new Set(JSON.parse(sessionStorage.reviewPaths))
      choose(works.value.filter(g=>g.files.some(f=>paths.has(f.path))))
      change('selected')
    }finally{sessionStorage.removeItem('reviewPaths')}
  }
})
onBeforeUnmount(()=>{disposed=true;clearTimeout(timer);clearTimeout(recoveryTimer);clearInterval(clock)})
</script>

<style src="../styles/media-library.css"></style>
