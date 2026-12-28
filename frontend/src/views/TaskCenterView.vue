<template>
  <CompareView v-if="isCompareView" />
  <section v-else class="task-center">
    <PageHeader kicker="任务中心" title="任务中心" description="集中查看字幕生成、翻译、转码、失败重试和历史记录。">
      <template #actions>
        <BaseButton type="button" :disabled="loading || busy" @click="refreshAll">刷新</BaseButton>
        <BaseButton type="button" :disabled="busy" @click="storageDialog = true">文件与存储</BaseButton>
        <BaseButton as="a" href="/docs" target="_blank" rel="noreferrer">API 文档</BaseButton>
      </template>
    </PageHeader>

    <section v-if="!focus" class="service-grid">
      <BaseCard as="button" class="service-card" type="button" @click="computeDialog = true">
        <span>算力端</span>
        <strong>{{ backendStateLabel }}</strong>
        <em :class="{ on: backendOnline, warn: backendPairingRequired }">{{ connection.subtitle_backend_url || '本机模式 / 未配置地址' }}</em>
        <i :class="{ on: backendOnline, warn: backendPairingRequired }"></i>
      </BaseCard>
      <BaseCard as="button" class="service-card" type="button" @click="translateDialog = true">
        <span>翻译后端</span>
        <strong>{{ activeProvider?.name || '未配置' }}</strong>
        <em :class="{ on: translationReady }">{{ translationReady ? '可用' : '待配置' }}</em>
        <i :class="{ on: translationReady }"></i>
      </BaseCard>
      <BaseCard as="button" class="service-card" type="button" @click="transcodeDialog = true">
        <span>转码设置</span>
        <strong>{{ transcodeSummary }}</strong>
        <em :class="{ on: postprocessSettings.auto_transcode_enabled }">
          {{ postprocessSettings.auto_transcode_enabled ? '自动转码已开启' : '自动转码未开启' }}
        </em>
        <i :class="{ on: postprocessSettings.auto_transcode_enabled }"></i>
      </BaseCard>
    </section>

    <NoticeBanner v-if="notice" >{{ notice }}</NoticeBanner>
    <NoticeBanner v-if="errorMessage" tone="error">{{ errorMessage }}</NoticeBanner>

    <NoticeBanner v-if="report" :tone="report.failed ? 'error' : 'info'">
      <details v-if="report.details.length" :open="report.failed" class="task-results">
        <summary>{{ report.summary }} 查看明细</summary>
        <ul><li v-for="(line, index) in report.details" :key="index">{{ line }}</li></ul>
      </details>
      <span v-else>{{ report.summary }}</span>
    </NoticeBanner>
    <NoticeBanner v-if="backendStatus.protocol_error" tone="error">{{ backendStatus.protocol_error }}。在途任务已保留。</NoticeBanner>
    <NoticeBanner v-if="refreshError" tone="error">{{ refreshError }}</NoticeBanner>

    <BaseCard class="task-panel" padding="none">
      <div class="panel-head">
        <div>
          <h2>{{ focus ? focusLabel(focus) : '任务管理' }}</h2>
          <p v-if="focus">包含进行中、待处理、暂停和历史记录。</p>
          <p v-else>翻页保留选择，切换分组、状态或来源会清空选择。</p>
        </div>
        <div class="bulk-actions">
          <BaseButton v-if="focus && backLabel" type="button" :disabled="busy" @click="router.back()">{{ backLabel }}</BaseButton>
          <BaseButton v-if="focus" type="button" :disabled="busy" @click="router.replace('/subtitles')">查看全部任务</BaseButton>
          <BaseButton v-if="!focus || pageCount > 1" type="button" :disabled="busy || !visibleJobs.length" @click="toggleSelectVisible">{{ allVisibleSelected ? '取消本页全选' : '全选本页' }}</BaseButton>
          <BaseButton v-if="!focus || taskPagination.total > 1" type="button" :disabled="busy || !visibleJobs.length" @click="selectMatching">全选筛选结果（{{ taskPagination.total }}）</BaseButton>
          <BaseButton v-if="selectedIds.size" type="button" :disabled="busy" @click="selectedIds.clear()">清空选择</BaseButton>
        </div>
      </div>
      <div v-if="!focus" class="toolbar">
        <div class="segmented">
          <button v-for="(label, key) in groupNames" :key="key" type="button" :disabled="busy" :class="{ active: taskTab === key }"
                  @click="taskTab = key">{{ label }} {{ taskCounts[key] || 0 }}</button>
        </div>
        <select v-model="origin" aria-label="任务来源" :disabled="busy">
          <option value="all">全部来源</option>
          <option v-for="key in origins" :key="key" :value="key">{{ originNames[key] || key }}</option>
        </select>
        <div v-if="statusTabs.length > 1" class="state-tabs">
          <button v-for="state in statusTabs" :key="state.key" type="button" :disabled="busy" :class="{ active: taskStatusTab === state.key }" @click="taskStatusTab = state.key">
            {{ state.label }} <em>{{ state.count }}</em>
          </button>
        </div>
      </div>
      <div v-if="selectedIds.size" class="selection-bar bulk-actions">
        <span>已选 {{ selectedIds.size }} 条</span>
        <BaseButton v-for="a in bulkActions" :key="a.key" type="button" :disabled="busy" @click="performBulk(a.key)">
          批量{{ a.label }}（{{ a.count }}）
        </BaseButton>
        <BaseButton variant="danger" type="button" :disabled="busy || !deletablePage" title="仅删除本页勾选的任务记录" @click="deleteSelected">删除本页所选</BaseButton>
      </div>

      <TaskTable
        :jobs="visiblePagedJobs"
        :selected-ids="selectedIds"
        :busy="busy"
        :pending-id="pendingId"
        @toggle="toggleJob"
        @retry="retryOne"
        @resume="resumeStandard"
        @run="performAction('run', [$event])"
        @cancel="cancelTask"
        @confirm-stopped="confirmStopped"
      />

      <div v-if="!visibleJobs.length" class="empty">{{ loading ? '正在读取任务…' : focus ? '暂未找到对应任务。新提交的任务会在收到回执后显示。' : '这个状态暂时没有任务。' }}</div>
      <div v-if="taskPagination.total && (!focus || pageCount > 1)" class="pagination">
        <select v-model.number="pageSize" aria-label="每页条数" :disabled="busy">
          <option v-for="n in [20, 50, 100]" :key="n" :value="n">每页 {{ n }} 条</option>
        </select>
        <BaseButton type="button" :disabled="page <= 1 || busy || loading" @click="changeTaskPage(page - 1)">上一页</BaseButton>
        <span>第 {{ page }} / {{ pageCount }} 页 · 显示 {{ taskPagination.start }}–{{ taskPagination.end }} / 共 {{ taskPagination.total }} 条</span>
        <BaseButton type="button" :disabled="page >= pageCount || busy || loading" @click="changeTaskPage(page + 1)">下一页</BaseButton>
      </div>
    </BaseCard>

    <TaskStorageDialog v-if="storageDialog" @close="storageDialog = false" />
    <TaskDialog v-if="computeDialog" title="Windows 算力端" @close="computeDialog = false">
      <div class="compute-settings">
        <section class="settings-section">
          <BaseSwitch v-model="computeEnabled" label="启用 Windows 算力端" />
          <div class="worker-connection-summary" :class="{ online: backendOnline, pairing: backendPairingRequired }">
            <div><strong>{{ workerConnectionTitle }}</strong><span>{{ backendPairingRequired ? '网络已经连通，请输入 Worker 显示的六位配对码' : backendStatus.readiness?.summary || connection.subtitle_backend_url || '可以自动扫描同一局域网中的 Worker' }}</span></div>
            <BaseButton type="button" :disabled="discoveringWorkers" @click="discoverWorkers(18181)">{{ discoveringWorkers ? '扫描中…' : '自动扫描' }}</BaseButton>
            <BaseButton type="button" :disabled="discoveringWorkers" @click="discoverWorkers(18191)">扫描 Beta</BaseButton>
          </div>
          <div v-if="discoveredWorkers.length" class="worker-discovery-list">
            <button v-for="worker in discoveredWorkers" :key="worker.url" type="button" :class="{ active: selectedWorker?.url === worker.url }" @click="selectWorker(worker)">
              <span><strong>{{ worker.hostname }}</strong><small>{{ worker.url }} · {{ worker.gpu?.name || '未检测到 NVIDIA GPU' }}</small></span>
              <em>{{ worker.build_version || 'dev' }} · {{ worker.readiness?.ready ? '环境就绪' : '需要配置' }}</em>
            </button>
          </div>
          <div class="form-grid compact-grid">
            <FormField label="算力端地址" wide>
              <input v-model.trim="connection.subtitle_backend_url" placeholder="可手动填写主机地址和端口，如 192.168.1.100:18181" @input="selectedWorker = null">
            </FormField>
            <FormField v-if="computeEnabled" label="六位配对码" wide hint="自动扫描或手动填写地址都可以配对；API Token 会自动生成并安全保存。">
              <div class="pairing-input"><input v-model.trim="pairingCode" inputmode="numeric" maxlength="6" placeholder="000000"><BaseButton variant="primary" type="button" :disabled="pairingWorker || pairingCode.length !== 6 || !connection.subtitle_backend_url" @click="pairSelectedWorker">{{ pairingWorker ? '配对中…' : '使用此地址配对' }}</BaseButton></div>
            </FormField>
          </div>
        </section>

        <section class="settings-section">
          <div class="compute-section-head"><strong>识别任务</strong><span>设备和计算精度由 Worker 根据硬件自动选择</span></div>
          <div class="form-grid compact-grid">
            <FormField label="当前 Whisper 模型" :hint="modelSelectionHint">
              <select v-model="settings.whisper_model" :disabled="!installedModels.length">
                <option v-for="model in installedModels" :key="model.name" :value="model.name">{{ model.name }}</option>
                <option v-if="!installedModels.length" value="">请先在 Worker 下载模型</option>
              </select>
            </FormField>
            <FormField label="并发策略" hint="自动模式使用 Worker 根据显存计算的安全上限。">
              <select v-model="settings.subtitle_workers_auto"><option :value="true">自动（推荐）</option><option :value="false">自定义</option></select>
            </FormField>
            <FormField v-if="!settings.subtitle_workers_auto" label="请求并发数" hint="最终并发不会超过 Worker 安全上限。">
              <input v-model.number="settings.subtitle_max_workers" type="number" min="1" max="4">
            </FormField>
          </div>
        </section>

        <details class="advanced-worker-settings">
          <summary>高级连接设置</summary>
          <div class="form-grid compact-grid">
            <FormField label="回调地址" wide>
              <input v-model.trim="settings.console_public_url" placeholder="默认使用当前 MovieMuse 地址">
            </FormField>
            <FormField label="路径映射" wide>
              <textarea v-model="settings.subtitle_path_map" rows="3" placeholder="/media=\\NAS\media"></textarea>
            </FormField>
          </div>
        </details>

        <section class="settings-section hardware-section">
          <div class="compute-section-head">
            <strong>硬件状态</strong>
          </div>
          <div class="hardware-grid">
            <div><span>CPU</span><strong>{{ backendStatus.hardware?.cpu || '未连接' }}</strong></div>
            <div><span>内存</span><strong>{{ memoryLabel }}</strong></div>
            <div><span>显卡</span><strong>{{ gpuLabel }}</strong></div>
            <div><span>执行配置</span><strong>{{ backendStatus.effective_config?.device || '自动' }} · {{ backendStatus.effective_config?.compute_type || '自动' }}</strong></div>
          </div>
        </section>
      </div>
      <template #actions>
        <BaseButton  type="button" @click="testBackend">测试联通</BaseButton>
        <BaseButton variant="primary"  type="button" :disabled="savingCompute" @click="saveComputeAll">{{ savingCompute ? '保存中' : '保存设置' }}</BaseButton>
      </template>
    </TaskDialog>

    <TaskDialog v-if="translateDialog" title="翻译后端" @close="translateDialog = false">
      <div class="provider-grid">
        <button v-for="provider in providerCards" :key="provider.value" type="button" :class="{ active: settings.default_translate_backend === provider.value }" @click="settings.default_translate_backend = provider.value">
          <strong>{{ provider.name }}</strong>
          <span>{{ provider.desc }}</span>
        </button>
      </div>
      <div class="translate-config-stack">
        <section class="translate-settings-section">
          <div class="section-head compact">
            <strong>{{ activeProvider?.name }} 配置</strong>
            <span>仅用于当前翻译后端</span>
          </div>
          <div class="form-grid">
            <FormField v-for="field in activeProviderFields" :key="field.key" :label="field.label" :hint="field.hint">
              <SecretInput v-if="field.secret" v-model.trim="settings[field.key]" autocomplete="off" :placeholder="field.placeholder" />
              <input v-else v-model.trim="settings[field.key]" :placeholder="field.placeholder">
            </FormField>
          </div>
        </section>
        <section v-if="llmBackendSelected" class="translate-settings-section llm-settings-section">
          <div class="section-head compact">
            <strong>LLM 通用参数</strong>
            <span>DeepSeek API 与本地 Ollama 共用，切换后端会保留</span>
          </div>
          <div class="form-grid">
          <FormField label="翻译风格">
            <select v-model="settings.openai_translation_style"><option value="faithful">忠实直译</option><option value="adult_natural">成人自然</option><option value="seductive">挑逗润色</option></select>
          </FormField>
          <FormField label="语气强度">
            <select v-model="settings.openai_style_intensity" :disabled="settings.openai_translation_style === 'faithful'"><option value="restrained">克制</option><option value="medium">中等</option><option value="strong">明显</option></select>
          </FormField>
          <FormField label="上下文参考" hint="翻译当前字幕时，额外参考前后字幕段数；只作语境判断，不会重复输出。">
            <input v-model.number="settings.openai_context_lines" type="number" min="0" max="4">
          </FormField>
          </div>
        </section>
        <section v-if="settings.default_translate_backend === 'deepseek'" class="translate-settings-section">
          <div class="section-head compact">
            <strong>DeepSeek 调度参数</strong>
            <span>控制任务数量、API 并发和单次请求大小</span>
          </div>
          <div class="form-grid">
          <FormField label="翻译任务并发数" hint="控制同时进入翻译中的字幕任务数量，建议 1-2。">
            <input v-model.number="settings.translation_max_workers" type="number" min="1" max="4">
          </FormField>
          <FormField label="单任务 API 并发数" hint="控制单个字幕任务内同时请求 DeepSeek 的批次数，建议 1-2。">
            <input v-model.number="settings.openai_max_concurrency" type="number" min="1" max="2">
          </FormField>
          <FormField label="每批字幕段数" hint="每次 API 请求包含的字幕段数，建议 8-12。">
            <input v-model.number="settings.openai_batch_size" type="number" min="1" max="12">
          </FormField>
          </div>
        </section>
      </div>
      <NoticeBanner v-if="translationConfigError" tone="error">{{ translationConfigError }}</NoticeBanner>
      <template #actions>
        <BaseButton as="RouterLink" to="/subtitles/compare" type="button" @click="translateDialog = false">翻译效果对比</BaseButton>
        <BaseButton  type="button" @click="testTranslate(settings.default_translate_backend)">测试</BaseButton>
        <BaseButton variant="primary"  type="button" :disabled="savingSettings || !!translationConfigError" @click="saveSettings()">{{ savingSettings ? '保存中' : '保存设置' }}</BaseButton>
      </template>
    </TaskDialog>

    <TaskDialog v-if="transcodeDialog" title="转码设置" @close="transcodeDialog = false">
      <div class="form-grid">
        <FormField label="编码方案">
          <select :value="activeEncodingKey" @change="selectEncodingPreset($event.target.value)">
            <option value="">自定义当前参数</option>
            <option v-for="preset in allEncodingPresets" :key="preset.key" :value="preset.key">
              {{ preset.name }}
            </option>
          </select>
        </FormField>
        <FormField label="编码器">
          <input v-model.trim="postprocessSettings.target_encoder">
        </FormField>
        <FormField label="Preset">
          <input v-model.trim="postprocessSettings.preset">
        </FormField>
        <FormField label="CQ / CRF">
          <input v-model.number="postprocessSettings.crf" type="number" min="12" max="51">
        </FormField>
        <FormField label="最大并发">
          <input v-model.number="postprocessSettings.max_concurrency" type="number" min="1" max="8">
        </FormField>
        <FormField label="下载目录">
          <input v-model.trim="postprocessSettings.download_dir" placeholder="/media/你的下载目录">
        </FormField>
        <FormField label="输出目录">
          <input v-model.trim="postprocessSettings.output_dir" placeholder="/media/你的输出目录">
        </FormField>
      </div>
      <div class="ffmpeg-send-panel">
        <div class="section-head">
          <h3>FFmpeg 设置来源</h3>
          <p>选择保存哪一组 FFmpeg 设置。选中的卡片会高亮，点击保存设置后同步到算力端。</p>
        </div>
        <div class="ffmpeg-mode-cards">
          <button type="button" class="choice-card" :class="{ active: ffmpegMode === 'standard' }" @click="setFfmpegMode('standard')">
            <strong>标准编码设置</strong>
            <span>使用上面选中的编码方案、Preset、CQ/CRF 自动生成命令。</span>
          </button>
          <button type="button" class="choice-card" :class="{ active: ffmpegMode === 'custom' }" @click="setFfmpegMode('custom')">
            <strong>自定义 FFmpeg 模板</strong>
            <span>直接保存一段标准 FFmpeg 命令模板，支持 {input}、{output}、{encoder} 等变量。</span>
          </button>
        </div>
        <textarea
          v-if="ffmpegMode === 'custom'"
          v-model.trim="postprocessSettings.ffmpeg_custom_template"
          class="ffmpeg-template"
          rows="3"
          placeholder='ffmpeg -hide_banner -nostdin -i "{input}" -c:v {encoder} {preset_flag} {preset} {quality_flag} {quality} -c:a copy "{output}" -y'
        ></textarea>
      </div>
      <div class="qb-option-head">
        <p>读取 qB 分类和标签后勾选，避免误接管其它下载。</p>
        <BaseButton  type="button" :disabled="loadingQbOptions" @click="loadQbOptions">{{ loadingQbOptions ? '读取中' : '读取 qB' }}</BaseButton>
      </div>
      <div class="chip-columns">
        <div>
          <h3>下载分类</h3>
          <label v-for="item in mergedQbCategories" :key="item" class="option-chip">
            <input v-model="postprocessSettings.allowed_categories" type="checkbox" :value="item">{{ item }}
          </label>
        </div>
        <div>
          <h3>种子标签</h3>
          <label v-for="item in mergedQbTags" :key="item" class="option-chip">
            <input v-model="postprocessSettings.required_tags" type="checkbox" :value="item">{{ item }}
          </label>
        </div>
      </div>
      <p v-if="qbOptionState" class="hint">{{ qbOptionState }}</p>
      <template #actions>
        <BaseButton  type="button" :disabled="busy" @click="runPostprocessQueue">立即执行队列</BaseButton>
        <BaseButton variant="primary"  type="button" :disabled="savingTranscode" @click="saveTranscodeSettings">{{ savingTranscode ? '保存中' : '保存设置' }}</BaseButton>
      </template>
    </TaskDialog>
  </section>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import { focusLabel, resumeUrl } from '../lib/taskLinks.mjs'
import CompareView from '../components/CompareView.vue'
import TaskDialog from '../components/TaskDialog.vue'
import TaskTable from '../components/TaskTable.vue'
import TaskStorageDialog from '../components/TaskStorageDialog.vue'
import { api, deleteJson, postJson } from '../lib/api'
import { submitTasks, taskReport } from '../lib/taskActions.mjs'
import { groupNames, filters, originNames, decisionNames, eligible, checkSelection } from '../lib/taskSelection.mjs'
import { standardDisplay } from '../lib/standardProgress.mjs'

const route = useRoute()
const router = useRouter()
const cache = useQueryClient()
const focus = computed(() => typeof route.query.focus === 'string' ? route.query.focus : '')
const backLabel = computed(() => {
  if (!focus.value) return ''
  const source = window.history.state?.back?.split('?')[0]
  return source === '/subscriptions' ? '返回订阅' : source === '/library' ? '返回媒体库' : ''
})
const storageDialog = ref(false)
const isCompareView = window.location.pathname === '/subtitles/compare'
const pageSize = ref(20)
const origin = ref(route.query.origin === 'subtitle' ? 'subtitle' : 'all')
const origins = ref([])
const ACTIVE_POLL_MS = 4000
const IDLE_POLL_MS = 15000
const HIDDEN_POLL_MS = 30000
const loading = ref(false)
const notice = ref('')
const errorMessage = ref('')
const taskTab = ref('current')
const taskStatusTab = ref('all')
const page = ref(1)
const taskItems = ref([])
const taskCounts = reactive({ current: 0, history: 0, paused: 0, running: 0, waiting: 0, detached: 0, failed: 0, completed: 0, total: 0 })
const taskPagination = reactive({ page: 1, page_size: pageSize.value, page_count: 1, total: 0, start: 0, end: 0 })
const backendStatus = ref({})
const computeDialog = ref(false)
const translateDialog = ref(false)
const transcodeDialog = ref(false)
const computeEnabled = ref(false)
const savingCompute = ref(false)
const savingSettings = ref(false)
const savingTranscode = ref(false)
const discoveringWorkers = ref(false)
const pairingWorker = ref(false)
const discoveredWorkers = ref([])
const selectedWorker = ref(null)
const pairingCode = ref('')
const loadingQbOptions = ref(false)
const qbOptionState = ref('')
const pendingAction = ref('')
const pendingId = ref('')
const busy = computed(() => !!pendingAction.value)
const report = ref(null)
const refreshError = ref('')
const selectedIds = reactive(new Map())
let refreshTimer = 0
let refreshGeneration = 0
let disposed = false

const connection = reactive({ subtitle_backend_url: '', subtitle_backend_token: '' })
const settings = reactive({
  whisper_model: 'large-v3',
  subtitle_max_workers: 1,
  subtitle_workers_auto: true,
  translation_max_workers: 1,
  subtitle_output_dir: '',
  subtitle_path_map: '',
  console_public_url: '',
  subtitle_api_token: '',
  default_translate_backend: 'google',
  google_translate_url: 'https://translate.google.com/translate_a/single',
  deepl_api_url: 'https://api-free.deepl.com/v2/translate',
  deepl_api_key: '',
  openai_base_url: 'https://api.deepseek.com',
  openai_api_key: '',
  openai_model: 'deepseek-chat',
  openai_batch_size: 12,
  openai_max_concurrency: 2,
  openai_translation_style: 'adult_natural',
  openai_style_intensity: 'medium',
  openai_context_lines: 2,
  openai_glossary: '',
  ollama_url: '',
  ollama_model: 'qwen2.5:7b'
})
const postprocessSettings = reactive({
  auto_transcode_enabled: false,
  auto_subtitle_enabled: false,
  worker_auto_run: false,
  download_dir: '/media/downloads',
  output_dir: '/media/processed',
  target_codec: 'av1',
  target_encoder: 'av1_nvenc',
  crf: 36,
  preset: 'p1',
  preset_flag: '-preset',
  ffmpeg_mode: 'standard',
  ffmpeg_standard_enabled: true,
  ffmpeg_custom_enabled: false,
  ffmpeg_custom_template: '',
  custom_encoding_presets: [],
  max_concurrency: 1,
  allowed_categories: [],
  required_tags: []
})
const qbOptions = reactive({ categories: [], tags: [] })

const providerCards = [
  { name: 'Google 免费翻译', value: 'google', desc: '默认优先 · 无需 API Key' },
  { name: 'DeepL API', value: 'deepl', desc: 'api-free.deepl.com' },
  { name: 'DeepSeek API', value: 'deepseek', desc: 'Base URL · API Key · 模型' },
  { name: '本地 Ollama', value: 'ollama', desc: 'OLLAMA_URL · 本地模型' }
]
const providerFields = {
  google: [{ key: 'google_translate_url', label: 'Google 免费接口', placeholder: 'https://translate.google.com/translate_a/single', hint: '默认可用，不需要 Key。' }],
  deepl: [{ key: 'deepl_api_key', label: 'DeepL API Key', placeholder: 'DeepL auth key', secret: true }, { key: 'deepl_api_url', label: 'DeepL API URL', placeholder: 'https://api-free.deepl.com/v2/translate' }],
  deepseek: [{ key: 'openai_base_url', label: 'DeepSeek API Base URL', placeholder: 'https://api.deepseek.com' }, { key: 'openai_api_key', label: 'DeepSeek API Key', placeholder: 'sk-...', secret: true }, { key: 'openai_model', label: 'DeepSeek 模型', placeholder: 'deepseek-chat' }],
  ollama: [{ key: 'ollama_url', label: 'Ollama URL', placeholder: 'http://127.0.0.1:11434' }, { key: 'ollama_model', label: 'Ollama 模型', placeholder: 'qwen2.5:7b' }]
}

const activeProvider = computed(() => providerCards.find((item) => item.value === settings.default_translate_backend))
const activeProviderFields = computed(() => providerFields[settings.default_translate_backend] || providerFields.google)
const llmBackendSelected = computed(() => ['deepseek', 'ollama'].includes(settings.default_translate_backend))
const backendPairingRequired = computed(() => !!backendStatus.value.pairing_required)
const backendOnline = computed(() => !!backendStatus.value.online && !backendPairingRequired.value)
const backendStateLabel = computed(() => {
  if (backendStatus.value.protocol_error) return '协议不兼容'
  if (backendPairingRequired.value) return '待配对'
  if (!backendOnline.value) return '离线'
  return backendStatus.value.compute_enabled === false ? '在线 · 已暂停接单' : '在线'
})
const workerConnectionTitle = computed(() => {
  if (!computeEnabled.value) return '算力端未启用'
  if (backendPairingRequired.value) return '算力端等待配对'
  if (backendStatus.value.protocol_error) return '两端协议不兼容'
  if (backendOnline.value && backendStatus.value.protocol_mode === 'legacy') return '算力端已连接 · 旧版兼容模式'
  if (backendOnline.value && backendStatus.value.negotiated_version) return '算力端已连接 · 协议 v' + backendStatus.value.negotiated_version
  return backendOnline.value ? '算力端已连接' : '等待连接算力端'
})
const computeCallbackWarning = computed(() => {
  if (!computeEnabled.value) return ''
  const value = String(settings.console_public_url || '').trim()
  if (!value) return '请填写 Unraid 回调地址，例如 http://unraid-host.local:18188。否则 Windows 算力端转码完成后无法通知控制端。'
  try {
    const parsed = new URL(value)
    const host = parsed.hostname.toLowerCase()
    if (['unraid-ip', 'windows-ip', 'localhost', '127.0.0.1', '0.0.0.0', '[::1]', '::1'].includes(host)) {
      return 'Unraid 回调地址不能使用占位符或本机地址，请改成 Windows 能访问的 Unraid 控制台地址。'
    }
    if (!['http:', 'https:'].includes(parsed.protocol)) {
      return 'Unraid 回调地址需要以 http:// 或 https:// 开头。'
    }
  } catch {
    return 'Unraid 回调地址格式不正确，请填写类似 http://unraid-host.local:18188 的完整地址。'
  }
  return ''
})
const translationReady = computed(() => {
  if (settings.default_translate_backend === 'google') return true
  if (settings.default_translate_backend === 'deepl') return !!settings.deepl_api_url && !!settings.deepl_api_key
  if (settings.default_translate_backend === 'deepseek') return !!settings.openai_base_url && !!settings.openai_api_key && !!settings.openai_model
  if (settings.default_translate_backend === 'ollama') return !!settings.ollama_url && !!settings.ollama_model
  return false
})
const translationConfigError = computed(() => {
  if (settings.default_translate_backend === 'google') return ''
  if (settings.default_translate_backend === 'deepl') {
    if (!settings.deepl_api_url) return '请填写 DeepL API URL。'
    if (!settings.deepl_api_key) return '请填写 DeepL API Key；未配置时不能保存为默认翻译后端。'
  }
  if (settings.default_translate_backend === 'deepseek') {
    if (!settings.openai_base_url) return '请填写 DeepSeek API Base URL。'
    if (!settings.openai_api_key) return '请填写 DeepSeek API Key；未配置时不能保存为默认翻译后端。'
    if (!settings.openai_model) return '请填写 DeepSeek 模型名。'
  }
  if (settings.default_translate_backend === 'ollama') {
    if (!settings.ollama_url) return '请填写 Ollama URL。'
    if (!settings.ollama_model) return '请填写本机实际安装的 Ollama 模型名。'
  }
  return ''
})

const transcodeJobLookup = computed(() => {
  const lookup = new Map()
  const items = backendStatus.value?.transcode_jobs?.items || []
  items.forEach((item) => {
    if (item?.id) lookup.set(String(item.id), item)
    if (item?.task_id && !lookup.has(String(item.task_id))) lookup.set(String(item.task_id), item)
  })
  return lookup
})
const adaptedJobs = computed(() => taskItems.value.map(item => {
  const job = item.source_type === 'subtitle'
    ? adaptSubtitleJob(item.raw, item.status_key)
    : adaptPostprocessJob(item.raw, item.status_key, item.can_retry)
  return { ...job, snapshot: item.snapshot, canDelete: job.canDelete && !item.raw.standard_progress && !['paused','archived'].includes(item.status_key), canRun: item.can_run, canRetry: item.can_retry,
    retryRecognition: item.retry_recognition, retryLabel: item.retry_recognition ? '重新识别并翻译' : job.retryLabel,
    cancelReviewJobId: item.cancel_review_job_id, canCancelTranscode: item.can_cancel_transcode, cancelBeforeDelete: item.cancel_before_delete }
}))
const runningStatusKeys = ['running', 'translating']
const statusTabs = computed(() => Object.entries({ all: '全部', ...filters[taskTab.value] })
  .map(([key, label]) => ({ key, label, count: taskCounts[key === 'all' ? taskTab.value : key] || 0 })))
const visibleJobs = computed(() => adaptedJobs.value)
const pageCount = computed(() => Math.max(1, Number(taskPagination.page_count || 1)))
const visiblePagedJobs = computed(() => visibleJobs.value)
const selectedJobs = computed(() => [...selectedIds.values()])
const pageSelection = computed(() => adaptedJobs.value.filter(job => selectedIds.has(job.id)))
const deletablePage = computed(() => pageSelection.value.length === selectedIds.size && pageSelection.value.every(job =>
  job.canDelete && job.snapshot.version === selectedIds.get(job.id).version && job.snapshot.status === selectedIds.get(job.id).status))
const bulkActions = computed(() => Object.entries(decisionNames)
  .map(([key, label]) => ({ key, label, count: selectedJobs.value.filter(job => eligible(job, key)).length }))
  .filter(a => a.count))
const allVisibleSelected = computed(() => visiblePagedJobs.value.length > 0 && visiblePagedJobs.value.every((job) => selectedIds.has(job.id)))
const memoryLabel = computed(() => {
  const memory = backendStatus.value.hardware?.memory
  return memory ? `${memory.label || ''} · ${memory.used_percent || 0}%` : '未连接'
})
const gpuLabel = computed(() => backendStatus.value.hardware?.gpus?.[0]?.label || '未检测')
const installedModels = computed(() => {
  const models = backendStatus.value?.settings?.local_models || []
  return models.filter((item) => item?.name && !String(item.name).startsWith('.'))
})
const modelSelectionHint = computed(() => {
  if (!installedModels.value.length) {
    const recommended = backendStatus.value?.model_recommendation?.recommended_model
    return recommended ? `推荐 ${recommended}，请先在 Worker 模型页下载。` : '请先在 Worker 模型页下载并验证模型。'
  }
  return `仅显示 Worker 已安装并验证的模型；当前共 ${installedModels.value.length} 个。`
})
const transcodeSummary = computed(() => transcodeFormatLabel(postprocessSettings.target_codec))
const allEncodingPresets = computed(() => [
  ...standardEncodingPresets,
  ...(postprocessSettings.custom_encoding_presets || []).map((preset, index) => ({
    key: `custom-${index}-${preset.name}`,
    name: preset.name,
    desc: `${preset.encoder} · ${preset.preset || 'preset'} · CQ/CRF ${preset.quality || 36}`,
    codec: preset.codec,
    encoder: preset.encoder,
    preset: preset.preset,
    preset_flag: preset.preset_flag || '-preset',
    quality: preset.quality || preset.crf || 36
  }))
])
const activeEncodingKey = computed(() => {
  const match = allEncodingPresets.value.find((preset) => (
    preset.codec === postprocessSettings.target_codec
    && preset.encoder === postprocessSettings.target_encoder
    && String(preset.preset) === String(postprocessSettings.preset)
    && Number(preset.quality) === Number(postprocessSettings.crf)
  ))
  return match?.key || ''
})
const ffmpegMode = computed(() => postprocessSettings.ffmpeg_mode || (postprocessSettings.ffmpeg_custom_enabled ? 'custom' : 'standard'))
const ffmpegPreview = computed(() => {
  const encoder = postprocessSettings.target_encoder || (String(postprocessSettings.target_codec || 'av1') === 'av1' ? 'av1_nvenc' : 'libx265')
  const qualityFlag = qualityFlagForEncoder(encoder)
  const presetFlag = postprocessSettings.preset_flag || '-preset'
  return `ffmpeg -hide_banner -nostdin -i "<输入文件>" -c:v ${encoder} ${presetFlag} ${postprocessSettings.preset || 'p1'} ${qualityFlag} ${postprocessSettings.crf || 36} -c:a copy "<输出文件>" -y`
})
const mergedQbCategories = computed(() => mergeUnique(qbOptions.categories, postprocessSettings.allowed_categories))
const mergedQbTags = computed(() => mergeUnique(qbOptions.tags, postprocessSettings.required_tags))

async function loadConsole() {
  const generation = ++refreshGeneration
  loading.value = true
  errorMessage.value = ''
  try {
    const [consolePayload, postprocessPayload] = await Promise.all([
      api('/api/subtitle/console'),
      api(taskCenterUrl())
    ])
    if (generation !== refreshGeneration) return
    Object.assign(connection, consolePayload.connection || {})
    computeEnabled.value = !!connection.subtitle_backend_url
    Object.assign(settings, consolePayload.compute_settings || {})
    settings.console_public_url = preferredConsolePublicUrl()
    applyPostprocessPayload(postprocessPayload)
    refreshError.value = ''
    backendStatus.value = postprocessPayload.worker_status || consolePayload.backend_status || {}
  } catch (error) {
    errorMessage.value = error.message || '读取任务中心失败'
  } finally {
    loading.value = false
  }
}

const standardEncodingPresets = [
  { key: 'av1-nvenc-balanced', name: 'AV1 NVENC · 均衡', desc: 'RTX 40/50 系列常用，速度快，体积小。', codec: 'av1', encoder: 'av1_nvenc', preset: 'p4', preset_flag: '-preset', quality: 32 },
  { key: 'av1-nvenc-fast', name: 'AV1 NVENC · 快速', desc: '适合批量转码，速度优先。', codec: 'av1', encoder: 'av1_nvenc', preset: 'p1', preset_flag: '-preset', quality: 36 },
  { key: 'av1-qsv', name: 'AV1 QSV', desc: 'Intel 核显/独显硬件编码。', codec: 'av1', encoder: 'av1_qsv', preset: 'medium', preset_flag: '-preset', quality: 34 },
  { key: 'av1-svt', name: 'SVT-AV1', desc: 'CPU AV1，质量好但速度较慢。', codec: 'av1', encoder: 'libsvtav1', preset: '8', preset_flag: '-preset', quality: 34 },
  { key: 'av1-aom', name: 'libaom-av1', desc: 'CPU AV1，高压缩率，速度最慢。', codec: 'av1', encoder: 'libaom-av1', preset: '6', preset_flag: '-cpu-used', quality: 34 },
  { key: 'h265-nvenc-balanced', name: 'H.265 NVENC · 均衡', desc: 'NVIDIA 硬件 H.265，兼容性更高。', codec: 'h265', encoder: 'hevc_nvenc', preset: 'p4', preset_flag: '-preset', quality: 28 }, // gitleaks:allow (encoder preset ID)
  { key: 'h265-nvenc-fast', name: 'H.265 NVENC · 快速', desc: '转码速度优先。', codec: 'h265', encoder: 'hevc_nvenc', preset: 'p1', preset_flag: '-preset', quality: 30 },
  { key: 'h265-qsv', name: 'H.265 QSV', desc: 'Intel Quick Sync H.265。', codec: 'h265', encoder: 'hevc_qsv', preset: 'medium', preset_flag: '-preset', quality: 28 },
  { key: 'h265-x265', name: 'libx265', desc: 'CPU H.265，画质稳定，速度较慢。', codec: 'h265', encoder: 'libx265', preset: 'medium', preset_flag: '-preset', quality: 24 }
]

async function refreshAll() {
  if (isCompareView) return
  const generation = ++refreshGeneration
  try {
    const payload = await api(taskCenterUrl())
    if (generation !== refreshGeneration) return
    applyPostprocessPayload(payload)
    backendStatus.value = payload.worker_status || backendStatus.value
    refreshError.value = ''
  } catch (error) {
    if (generation === refreshGeneration) refreshError.value = `列表刷新失败，当前数据可能已过期。${error.message || ''}`
  }
}

async function testBackend() {
  notice.value = '正在测试算力端连接...'
  const body = new FormData()
  body.set('subtitle_backend_url', connection.subtitle_backend_url || '')
  body.set('subtitle_backend_token', connection.subtitle_backend_token || '')
  try {
    const response = await fetch('/api/subtitle/backend/test', { method: 'POST', body })
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(payload.detail || '连接失败')
    backendStatus.value = payload
    notice.value = '连接成功，可以保存这个地址。'
  } catch (error) {
    errorMessage.value = error.message || String(error)
    notice.value = ''
  }
}

async function saveConnection() {
  const result = await postJson('/api/subtitle/connection', {
    subtitle_backend_url: computeEnabled.value ? connection.subtitle_backend_url : '',
    subtitle_backend_token: computeEnabled.value ? connection.subtitle_backend_token : ''
  })
  Object.assign(connection, result.connection || {})
  backendStatus.value = result.backend_status || backendStatus.value
  return result
}

async function discoverWorkers(port = 18181) {
  discoveringWorkers.value = true
  errorMessage.value = ''
  try {
    const host = window.location.hostname || ''
    const payload = await api(`/api/subtitle/discovery?host=${encodeURIComponent(host)}&port=${port}`)
    discoveredWorkers.value = payload.workers || []
    if (discoveredWorkers.value.length === 1) selectWorker(discoveredWorkers.value[0])
    notice.value = discoveredWorkers.value.length
      ? `发现 ${discoveredWorkers.value.length} 台 MovieMuse Worker。`
      : `没有在 ${payload.network || '当前局域网'} 找到 Worker，可保留手动填写地址。`
  } catch (error) {
    errorMessage.value = error.message || '自动扫描失败'
  } finally {
    discoveringWorkers.value = false
  }
}

function selectWorker(worker) {
  selectedWorker.value = worker
  connection.subtitle_backend_url = worker.url || ''
  computeEnabled.value = true
  pairingCode.value = ''
}

function preferredConsolePublicUrl() {
  const saved = String(settings.console_public_url || '').trim().replace(/\/+$/, '')
  const current = String(window.location.origin || '').trim().replace(/\/+$/, '')
  if (!saved) return current
  try {
    const savedUrl = new URL(saved)
    const currentUrl = new URL(current)
    const staleDockerPort = savedUrl.hostname === currentUrl.hostname
      && savedUrl.port === '18180'
      && currentUrl.port !== '18180'
    return staleDockerPort ? current : saved
  } catch {
    return saved
  }
}

async function pairSelectedWorker() {
  let workerUrl = String(connection.subtitle_backend_url || '').trim().replace(/\/+$/, '')
  if (!workerUrl) return
  if (!/^https?:\/\//i.test(workerUrl)) workerUrl = `http://${workerUrl}`
  connection.subtitle_backend_url = workerUrl
  pairingWorker.value = true
  errorMessage.value = ''
  try {
    settings.console_public_url = preferredConsolePublicUrl()
    const result = await postJson('/api/subtitle/pair', {
      worker_url: workerUrl,
      pairing_code: pairingCode.value,
      controller_url: settings.console_public_url
    })
    Object.assign(connection, result.connection || {})
    backendStatus.value = result.backend_status || backendStatus.value
    pairingCode.value = ''
    selectedWorker.value = null
    notice.value = result.sync_warning || '算力端配对成功，API Token 已自动保存。'
    await loadConsole()
  } catch (error) {
    errorMessage.value = error.message || '算力端配对失败'
  } finally {
    pairingWorker.value = false
  }
}

async function saveSettings(closeDialog = true) {
  savingSettings.value = true
  errorMessage.value = ''
  try {
    if (translationConfigError.value) throw new Error(translationConfigError.value)
    refreshGeneration += 1
    const payload = await postJson('/api/subtitle/settings', { ...settings })
    Object.assign(settings, payload.settings || {})
    backendStatus.value = payload.backend_status || backendStatus.value
    notice.value = payload.warning || '翻译后端设置已保存。'
    if (closeDialog) translateDialog.value = false
    return payload
  } catch (error) {
    errorMessage.value = error.message || '保存翻译设置失败'
  } finally {
    savingSettings.value = false
  }
}

async function saveComputeAll() {
  savingCompute.value = true
  errorMessage.value = ''
  try {
    settings.console_public_url = preferredConsolePublicUrl()
    if (computeCallbackWarning.value) {
      throw new Error(computeCallbackWarning.value)
    }
    refreshGeneration += 1
    const connectionResult = await saveConnection()
    const settingsResult = await saveSettings(false)
    if (!settingsResult) return
    computeDialog.value = false
    await loadConsole()
    notice.value = connectionResult.sync_warning
      || settingsResult?.warning
      || (connectionResult.settings_synced ? '算力端设置已保存，并已同步控制端配置。' : '算力端设置已保存。')
  } catch (error) {
    errorMessage.value = error.message || '保存算力端设置失败'
  } finally {
    savingCompute.value = false
  }
}

async function testTranslate(backend) {
  try {
    const payload = await postJson('/api/subtitle/translate/test', {
      backend,
      text: 'クッションがいっぱいある、かわいい',
      source_language: 'ja',
      target_language: 'zh',
      settings
    })
    notice.value = `翻译测试可用：${payload.translated_text || payload.status || 'ok'}`
  } catch (error) {
    errorMessage.value = `翻译测试失败：${error.message || error}`
  }
}

async function loadQbOptions() {
  loadingQbOptions.value = true
  qbOptionState.value = '读取中...'
  try {
    const payload = await api('/api/integrations/qbittorrent/options')
    qbOptions.categories = payload.categories || []
    qbOptions.tags = payload.tags || []
    qbOptionState.value = payload.status === 'ok' ? '已读取 qB 可选分类和标签。' : (payload.message || '读取失败，已保留当前配置。')
  } catch (error) {
    qbOptionState.value = error.message || String(error)
  } finally {
    loadingQbOptions.value = false
  }
}

async function saveTranscodeSettings() {
  if (ffmpegMode.value === 'custom' && !String(postprocessSettings.ffmpeg_custom_template || '').trim()) {
    errorMessage.value = '请填写自定义 FFmpeg 模板，或选择标准编码设置。'
    return
  }
  savingTranscode.value = true
  try {
    refreshGeneration += 1
    const payload = await postJson('/api/postprocess/ffmpeg-settings/apply', {
      ...postprocessSettings,
      ffmpeg_standard_command: ffmpegPreview.value
    })
    Object.assign(postprocessSettings, normalizePostprocessSettings(payload.settings || {}))
    transcodeDialog.value = false
    notice.value = payload.warning || '转码设置已保存。'
    await loadPostprocessSettings()
  } catch (error) {
    errorMessage.value = error.message || '保存转码设置失败'
  } finally {
    savingTranscode.value = false
  }
}

async function loadPostprocessSettings() {
  const generation = ++refreshGeneration
  const payload = await api('/api/postprocess/settings')
  if (generation !== refreshGeneration) return
  Object.assign(postprocessSettings, normalizePostprocessSettings(payload.settings || {}))
}

function applyEncodingPreset(preset) {
  postprocessSettings.target_codec = preset.codec || 'av1'
  postprocessSettings.target_encoder = preset.encoder || ''
  postprocessSettings.preset = String(preset.preset || 'p1')
  postprocessSettings.preset_flag = preset.preset_flag || '-preset'
  postprocessSettings.crf = Number(preset.quality || preset.crf || 36)
}

function selectEncodingPreset(key) {
  const preset = allEncodingPresets.value.find((item) => item.key === key)
  if (preset) applyEncodingPreset(preset)
}

function setFfmpegMode(mode) {
  postprocessSettings.ffmpeg_mode = mode === 'custom' ? 'custom' : 'standard'
  postprocessSettings.ffmpeg_standard_enabled = postprocessSettings.ffmpeg_mode === 'standard'
  postprocessSettings.ffmpeg_custom_enabled = postprocessSettings.ffmpeg_mode === 'custom'
}

function qualityFlagForEncoder(encoder) {
  if (['av1_qsv', 'hevc_qsv'].includes(String(encoder))) return '-global_quality'
  return String(encoder || '').endsWith('_nvenc') ? '-cq' : '-crf'
}

function transcodeFormatLabel(codec) {
  return String(codec || 'av1').toLowerCase() === 'h265' ? 'H.265' : 'AV1'
}

function applyPostprocessPayload(payload = {}) {
  const items = Array.isArray(payload.items) ? payload.items : []
  taskItems.value = items
  origins.value = payload.origins || []
  Object.assign(taskCounts, { paused: 0 }, payload.counts || {})
  Object.assign(taskPagination, payload.pagination || {})
  page.value = Number(taskPagination.page || 1)
  if (!transcodeDialog.value && !savingTranscode.value) {
    Object.assign(postprocessSettings, normalizePostprocessSettings(payload.settings || {}))
  }
}

function taskCenterUrl() {
  const params = new URLSearchParams({
    scope: taskTab.value,
    category: taskStatusTab.value,
    origin: origin.value,
    page: String(page.value),
    page_size: String(pageSize.value)
  })
  if (focus.value) params.set('focus', focus.value)
  return `/api/task-center?${params.toString()}`
}

async function changeTaskPage(nextPage) {
  const target = Math.max(1, Math.min(pageCount.value, Number(nextPage || 1)))
  if (target === page.value) return
  page.value = target
  taskItems.value = []
  await refreshAll()
}

function runPostprocessQueue() {
  return withTaskAction('queue', '', async () => {
    const payload = await postJson('/api/subscriptions/tasks/postprocess_qb/run', {})
    const tasks = payload.result?.queue_auto_run?.tasks || []
    const failures = tasks.filter(task => task.error || ['failed', 'conflict'].includes(task.status))
    if (failures.length) {
      errorMessage.value = failures.map(task => task.error || task.message || task.validation?.reason || '后处理执行失败').join('；')
    } else {
      notice.value = '后处理链路已触发。'
    }
  })
}

function toggleJob(id) {
  const job = adaptedJobs.value.find(item => item.id === id)
  if (job) selectedIds.has(id) ? selectedIds.delete(id) : selectedIds.set(id, job.snapshot)
}

function toggleSelectVisible() {
  if (allVisibleSelected.value) visiblePagedJobs.value.forEach((job) => selectedIds.delete(job.id))
  else visiblePagedJobs.value.forEach(job => selectedIds.set(job.id, job.snapshot))
}

function resumeStandard(job) {
  return withTaskAction('resume', job.id, async () => {
    await postJson(resumeUrl(job.raw.av_id, job.rawId))
    cache.invalidateQueries({ queryKey: ['subscriptions', 'av'], refetchType: 'none' })
    notice.value = job.title + ' 已提交复查，沿用原任务和下载记录。'
  })
}

function retryOne(job) {
  if (job.sourceType === 'subtitle' && job.statusKey === 'completed' && !job.raw.partial_success &&
      !window.confirm('确认重新生成这部影片的字幕？')) return
  return performAction('retry', [job])
}

function selectMatching() {
  return withTaskAction('select', '', async () => {
    const result = await api(taskCenterUrl() + '&selection=true')
    selectedIds.clear()
    for (const job of result.selection) selectedIds.set(job.id, job)
  })
}

function performBulk(action) {
  return withTaskAction(action, '', async () => {
    const fresh = await api(taskCenterUrl() + '&selection=true')
    const { valid, skipped } = checkSelection(selectedJobs.value, fresh.selection, action)
    const description = action === 'restore' ? '恢复之前的任务状态，排队任务可再次被调度。'
      : ['pause', 'archive'].includes(action) ? '仅调整任务记录，保留文件和做种。' : '任务将按并发限制执行。'
    if (valid.length && !window.confirm(`已选 ${selectedIds.size} 条，可${decisionNames[action]} ${valid.length} 条，跳过 ${skipped.length} 条。\n${description}\n确认继续？`)) return
    const results = [...skipped]
    for (let i = 0; i < valid.length; i += 100) {
      const chunk = valid.slice(i, i + 100)
      if (action === 'retry' || (action === 'run' && !chunk[0].scheduled)) {
        results.push(...await submitTasks(action, chunk, { postJson, deleteJson }, { bulk: true }))
      } else {
        const payload = await postJson('/api/task-center/decision', {
          action, confirmed: true, items: chunk.map(job => ({ id: job.rawId, version: job.version, status: job.status }))
        })
        payload.results.forEach((result, j) => results.push({ job: chunk[j], ...result }))
      }
      report.value = taskReport(action, results, selectedIds)
    }
    report.value = taskReport(action, results, selectedIds)
  })
}

function performAction(action, jobs, bulk = false) {
  if (!jobs.length) return
  return withTaskAction(action, bulk ? '' : jobs[0].id, async () => {
    const results = await submitTasks(action, jobs, { postJson, deleteJson }, { bulk })
    report.value = taskReport(action, results, selectedIds)
  })
}

async function withTaskAction(action, jobId, submit) {
  if (busy.value) return
  clearRefreshTimer()
  pendingAction.value = action
  pendingId.value = jobId
  refreshGeneration += 1
  errorMessage.value = ''
  notice.value = ''
  report.value = null
  try {
    await submit()
  } catch (error) {
    errorMessage.value = error.message || '操作未确认，请刷新核对'
  } finally {
    if (!disposed) await refreshAll()
    pendingId.value = ''
    pendingAction.value = ''
    scheduleRefresh()
  }
}

function confirmStopped(job) {
  const message = `请先在接收端核对「${job.title}」的 FFmpeg 进程。\n执行 ID  ${job.cancelReviewJobId}\n\n确认本次转码已经停止？此操作将结束取消等待，保留任务记录和文件，不会终止进程。`
  if (job.cancelReviewJobId && window.confirm(message)) return performAction('confirmStopped', [job])
}

function cancelTask(job) {
  if (job.canCancelTranscode && !window.confirm(`确认停止「${job.title}」的转码？将终止本次 FFmpeg 进程，保留任务记录和已有文件。`)) return
  return performAction('cancel', [job])
}

function deleteSelected() {
  if (!deletablePage.value) return
  const targets = pageSelection.value
  if (busy.value || !targets.length || targets.some(job => !job.canDelete)) return
  const activeCount = targets.filter(job => job.cancelBeforeDelete).length
  const names = targets.slice(0, 5).map((job) => job.title).join('、')
  const activeLabel = activeCount > 0 ? `\n其中 ${activeCount} 个运行中或等待中的任务将先请求取消。转码停止未确认时会保留记录。` : ''
  const ok = window.confirm(`将删除 ${targets.length} 个任务记录${names ? `：${names}` : ''}。不会删除媒体文件或字幕结果。${activeLabel}\n继续吗？`)
  if (ok) return performAction('delete', targets, true)
}

function adaptSubtitleJob(job, statusKey) {
  const path = String(job.video_path || '')
  const title = path.replaceAll('\\', '/').split('/').filter(Boolean).pop() || path || '未命名任务'
  const percent = statusKey === 'completed' ? 100 : Math.round(clampPercent(Number(job.progress) || 0) * 100)
  return {
    raw: job,
    id: `subtitle:${job.id}`,
    fileId: job.id,
    sourceType: 'subtitle',
    phase: 'subtitle',
    phaseLabel: job.failure_stage === 'translation' || statusKey === 'translating' ? '翻译' : '字幕',
    title,
    path,
    statusKey,
    statusLabel: job.partial_success ? '识别完成 · 翻译失败' : statusLabel(statusKey),
    progressTone: progressTone(statusKey),
    createdLabel: formatTime(job.created_at),
    createdAt: job.created_at,
    updatedAt: job.updated_at,
    finishedAt: job.finished_at,
    modelLabel: `${job.model || 'large-v3'} / ${job.source_language || 'auto'} => ${job.target_language || 'zh'}`,
    showProgress: runningStatusKeys.includes(statusKey) || percent > 0,
    progressPercent: percent,
    progressDetail: job.error || job.message || '',
    retryLabel: job.partial_success ? '仅重试翻译' : statusKey === 'completed' ? '重新生成' : '重试',
    canDelete: true,
    canCancel: false,
    resultSrt: job.translated_srt || job.bilingual_srt
  }
}

function legacyProgress(task, key) {
  if (task.standard_progress || key !== 'completed') return {}
  const sub = task.linked_subtitle || task.data?.subtitle_status
  const caption = task.data?.subtitle_failure || String(task.error_code || '').includes('subtitle_') ? '待修复'
    : sub?.partial_success ? '翻译失败' : { completed: '已生成', failed: '失败', running: '生成中' }[sub?.status]
  const stage = (name, text, state) => ({ key: name, name, text: text || '未核验', state: state || (text ? 'done' : 'waiting') })
  return { stages: [
    stage('视频处理', task.output_path ? '已完成' : ''),
    stage('字幕', caption, sub?.partial_success || sub?.status === 'failed' || caption === '待修复' ? 'held' : caption === '生成中' ? 'running' : ''),
    stage('入库', task.library_verified ? '已确认' : '')
  ], showProgress: true }
}

function adaptPostprocessJob(task, statusKey, canRetry) {
  const phase = postprocessPhase(task.status)
  const repairingSubtitle = task.status === 'subtitle_processing' && !!task.data?.subtitle_repair_only
  const qbIssue = postprocessQbIssue(task, statusKey)
  const avId = task.av_id || task.id || '后处理任务'
  const workerJob = phase === 'transcode' ? findTranscodeJob(task) : null
  const progressInfo = postprocessProgressInfo(task, phase, statusKey, workerJob, qbIssue)
  const waitingDetail = postprocessWaitingDetail(task, statusKey, qbIssue)
  const displayPath = postprocessDisplayPath(task, waitingDetail, qbIssue)
  const subtitleRepairable = task.status === 'completed' && canRetry
  return {
    raw: task,
    id: `postprocess:${task.id}`,
    rawId: task.id,
    sourceType: 'postprocess',
    phase,
    phaseLabel: postprocessPhaseLabel(task, phase),
    title: phase === 'subtitle' ? `${avId} · 生成字幕` : phase === 'transcode' ? `${avId} · 转码` : avId,
    path: displayPath,
    statusKey,
    statusLabel: statusKey === 'archived' ? '已归档' : statusKey === 'paused' ? '已暂停' :
      subtitleRepairable ? '字幕待修复' : task.library_verified && statusKey === 'completed' ? '已入库' : task.dispatch_blocked ? '同番号待核对' : task.error_code === 'worker_cancel_review' ? '待核对停止' : postprocessStatusLabel(task.status, phase, statusKey, qbIssue, task.error_code),
    progressTone: postprocessProgressTone(task.status, statusKey, qbIssue),
    createdLabel: formatTime(task.created_at),
    createdAt: task.created_at,
    updatedAt: task.updated_at || task.created_at,
    finishedAt: task.finished_at,
    modelLabel: `${(task.target_codec || postprocessSettings.target_codec || 'av1').toUpperCase()} · ${originNames[task.task_type] || task.task_type || '后处理'}`,
    ...progressInfo,
    repairingSubtitle,
    progressDetail: (task.batch_pending && '已加入手动队列，等待可用算力')
      || (statusKey === 'archived' && '已保留原始记录与文件')
      || (task.status === 'paused' && '已暂停排队，可勾选后恢复')
      || (statusKey === 'skipped' && task.error_message)
      || (task.automation_held && '早于自动处理起始时间，已保留原记录。')
      || (task.before_automation_start && (task.error_message || '早于自动处理起始时间，已暂停重试。'))
      || (task.dispatch_blocked && '同番号有多条任务，已暂停派发。请核对来源和文件路径。')
      || (task.retry_blocked && '同番号已有待处理任务，暂时无法重试。请先核对任务来源和文件路径。')
      || (['sent_to_worker', 'transcoding', 'subtitle_processing'].includes(task.status) && task.data?.worker_sync?.message)
      || (task.status === 'completed' && task.data?.subtitle_failure?.message)
      || task.error_message || progressInfo.progressDetail || waitingDetail,
    retryLabel: subtitleRepairable ? '仅重试翻译' : '重试',
    canDelete: true,
    canCancel: !['completed', 'ignored'].includes(String(task.status || '')),
    resultSrt: '',
    ...legacyProgress(task, statusKey),
    ...standardDisplay(task, workerJob)
  }
}

function findTranscodeJob(task) {
  const data = task?.data || {}
  const workerJobId = data.worker_job_id || data.worker_result?.job_id || data.worker_result?.id
  const live = transcodeJobLookup.value.get(String(workerJobId || task.id))
  if (live && (!data.worker_id || live.worker_id === data.worker_id) && (!live.task_id || live.task_id === task.id)) return live
  return data.worker_sync?.progress || null
}

function postprocessQbIssue(task, statusKey) {
  const state = String(task?.data?.qb_state || '').trim()
  if (state === 'missingFiles' && ['failed', 'detached'].includes(statusKey)) {
    if (statusKey === 'detached') {
      return {
        type: 'qb_source_trashed',
        statusKey: 'detached',
        label: '源文件已清理',
        path: task?.output_path || task?.input_path || task?.data?.content_path || '源文件已移动到 trash',
        detail: '源文件已移动到 trash，qB 显示文件丢失是正常现象。'
      }
    }
    return {
      type: 'qb_missing_files',
      statusKey: 'failed',
      label: '文件丢失',
      path: task?.data?.content_path || task?.input_path || task?.output_path || 'qB 文件丢失',
      detail: 'qB 标记文件丢失，请在 qB 中重新校验或重新下载。'
    }
  }
  return null
}

function postprocessProgressInfo(task, phase, statusKey, workerJob, qbIssue = null) {
  if (qbIssue) {
    const completed = statusKey === 'detached'
    return {
      showProgress: completed,
      progressPercent: completed ? 100 : 0,
      progressLabel: completed ? '100%' : '',
      progressDetail: qbIssue.detail
    }
  }
  const status = String(task?.status || '')
  if (status === 'downloading') {
    const progress = clampPercent(Number(task?.data?.qb_progress || 0))
    const percent = Math.round(progress * 100)
    return {
      showProgress: percent > 0,
      progressPercent: percent,
      progressLabel: percent > 0 ? `${percent}%` : '',
      progressDetail: percent > 0 ? `qB 下载中 ${percent}%` : 'qB 下载中'
    }
  }
  if (phase !== 'transcode' && statusKey !== 'translating') {
    const completed = statusKey === 'completed'
    return {
      showProgress: completed,
      progressPercent: completed ? 100 : 0,
      progressLabel: completed ? '100%' : '',
      progressDetail: ''
    }
  }
  const subtitleStatus = phase === 'subtitle' ? task?.data?.subtitle_status || {} : {}
  const rawProgress = Number(phase === 'subtitle' ? subtitleStatus.progress
    : workerJob?.progress ?? task?.data?.worker_result?.progress ?? task?.data?.transcode_progress)
  const fallbackProgress = statusKey === 'completed'
    ? 1
    : String(task?.status || '') === 'worker_done' || String(task?.status || '') === 'transcode_validating'
      ? 0.98
      : statusKey === 'running'
        ? 0.02
        : 0
  const progress = clampPercent(Number.isFinite(rawProgress) ? rawProgress : fallbackProgress)
  const percent = Math.round(progress * 100)
  const workerStatus = String(workerJob?.status || '')
  const detail = transcodeProgressDetail(workerJob)
    || (subtitleStatus.message ? String(subtitleStatus.message) : '')
    || (workerStatus === 'queued' ? '算力端排队中' : '')
    || (workerStatus === 'failed' ? (workerJob?.error || '算力端转码失败') : '')
    || (statusKey === 'running' ? '等待算力端回报进度' : '')
  return {
    showProgress: statusKey === 'running' || statusKey === 'translating' || percent > 0,
    progressPercent: percent,
    progressLabel: `${percent}%`,
    progressDetail: detail
  }
}

function postprocessPhaseLabel(task, phase) {
  const taskType = String(task?.task_type || '')
  if (phase === 'transcode') return '转码'
  if (phase === 'subtitle') return '字幕'
  if (taskType.startsWith('wash_')) return '洗版'
  if (taskType === 'subscription') return '订阅'
  if (taskType === 'external_qb') return '外部 qB'
  return '后处理'
}

function transcodeProgressDetail(job) {
  if (!job) return ''
  if (job.message) return job.message
  const parts = []
  const processed = Number(job.processed_seconds || 0)
  const duration = Number(job.duration || 0)
  if (processed && duration) parts.push(`${formatDuration(processed)} / ${formatDuration(duration)}`)
  if (job.fps) parts.push(`${job.fps} fps`)
  if (job.speed) parts.push(job.speed)
  if (job.frame) parts.push(`frame ${job.frame}`)
  return parts.join(' · ') || job.last_progress_line || ''
}

function clampPercent(value) {
  return Math.max(0, Math.min(1, value))
}

function postprocessPhase(status) {
  const value = String(status || '')
  if (['subtitle_processing', 'subtitle_validating', 'transcode_done'].includes(value)) return 'subtitle'
  if (['sent_to_worker', 'transcoding', 'worker_done', 'transcode_validating'].includes(value)) return 'transcode'
  return 'postprocess'
}

function postprocessStatusLabel(status, phase, statusKey, qbIssue = null, errorCode = '') {
  if (statusKey === 'skipped') return errorCode === 'queue_existing' ? '已复用成品' : '已保留其他版本'
  if (status === 'cancel_pending') return '等待取消确认'
  if (qbIssue) return qbIssue.label
  if (String(status || '') === 'dispatching') return '派发中'
  if (statusKey === 'running' && phase === 'transcode') return '转码中'
  if (statusKey === 'running') return { version_validating: '校验成品', jellyfin_refreshing: '刷新媒体库', mteam_searching: '搜索资源' }[status] || '运行中'
  if (statusKey === 'cancelled') return '已取消'
  if (statusKey === 'translating' && phase === 'subtitle') return '生成字幕中'
  if (statusKey === 'queued') {
    const value = String(status || '')
    if (value === 'waiting_worker') return '等待算力端'
    if (value === 'waiting_input') return '等待输入文件'
    if (value === 'ready_to_run') return '等待队列'
    if (['torrent_pushed', 'downloading'].includes(value)) return '等待下载'
    if (value === 'created') return '未接管'
    return '等待中'
  }
  if (statusKey === 'failed') return '失败'
  if (statusKey === 'completed') return '已完成'
  if (statusKey === 'detached') return '源文件已清理'
  return status || statusLabel(statusKey)
}

function postprocessWaitingDetail(task, statusKey, qbIssue = null) {
  if (qbIssue) return qbIssue.detail
  if (statusKey !== 'queued') return ''
  const status = String(task?.status || '')
  if (status === 'waiting_worker') return '算力端离线或未就绪'
  if (status === 'waiting_input') return '等待下载完成或路径回写'
  if (status === 'ready_to_run') {
    if (task?.input_path) return '等待队列执行'
    return '等待链路写入输入文件'
  }
  if (status === 'torrent_pushed') return '等待 qB 下载完成并回写路径'
  if (status === 'downloading') {
    const progress = Number(task?.data?.qb_progress)
    return Number.isFinite(progress) && progress > 0 ? `qB 下载中 ${Math.round(progress * 100)}%` : 'qB 下载中'
  }
  if (status === 'created') return '未匹配到 qB 的 moviemuse 标签下载；如果文件已在媒体库，请手动触发后处理。'
  return task?.error_message || ''
}

function postprocessDisplayPath(task, waitingDetail, qbIssue = null) {
  if (qbIssue) return qbIssue.path
  const status = String(task?.status || '')
  if (task?.input_path) return task.input_path
  if (task?.output_path) return task.output_path
  if (status === 'created') return '未接管下载文件'
  if (status === 'ready_to_run') return '等待输入文件'
  return task?.error_message || waitingDetail || '等待链路写入输入文件'
}

function progressTone(statusKey) {
  if (statusKey === 'completed') return 'completed'
  if (statusKey === 'detached') return 'detached'
  if (statusKey === 'failed') return 'failed'
  if (runningStatusKeys.includes(statusKey)) return 'running'
  return 'queued'
}

function postprocessProgressTone(status, statusKey, qbIssue = null) {
  if (statusKey === 'skipped') return 'idle'
  if (qbIssue) return qbIssue.statusKey === 'detached' ? 'detached' : 'failed'
  if (String(status || '') === 'created') return 'idle'
  return progressTone(statusKey)
}

function statusLabel(status) {
  return { queued: '等待中', translation_queued: '等待翻译', cancelled: '已取消', running: '运行中', translating: '翻译中', failed: '失败', completed: '已完成', detached: '源文件已清理' }[status] || status
}

function normalizePostprocessSettings(payload = {}) {
  return {
    auto_transcode_enabled: !!payload.auto_transcode_enabled,
    auto_subtitle_enabled: !!payload.auto_subtitle_enabled,
    worker_auto_run: !!payload.worker_auto_run,
    download_dir: payload.download_dir || '/media/downloads',
    output_dir: payload.output_dir || '/media/processed',
    target_codec: payload.target_codec || 'av1',
    target_encoder: payload.target_encoder || (payload.target_codec === 'h265' ? 'libx265' : 'av1_nvenc'),
    crf: Number(payload.crf || 36),
    preset: payload.preset || 'p1',
    preset_flag: payload.preset_flag || '-preset',
    ffmpeg_mode: payload.ffmpeg_mode || (payload.ffmpeg_custom_enabled ? 'custom' : 'standard'),
    ffmpeg_standard_enabled: payload.ffmpeg_mode ? payload.ffmpeg_mode === 'standard' : payload.ffmpeg_standard_enabled !== false,
    ffmpeg_custom_enabled: payload.ffmpeg_mode ? payload.ffmpeg_mode === 'custom' : !!payload.ffmpeg_custom_enabled,
    ffmpeg_custom_template: payload.ffmpeg_custom_template || '',
    custom_encoding_presets: Array.isArray(payload.custom_encoding_presets) ? payload.custom_encoding_presets : [],
    max_concurrency: Number(payload.max_concurrency || 1),
    allowed_categories: Array.isArray(payload.allowed_categories) ? payload.allowed_categories : [],
    required_tags: Array.isArray(payload.required_tags) ? payload.required_tags : []
  }
}

function mergeUnique(primary = [], secondary = []) {
  return Array.from(new Set([...(primary || []), ...(secondary || [])].map((item) => String(item || '').trim()).filter(Boolean)))
}

function formatTime(value) {
  if (!value) return '未知时间'
  const date = new Date(Number(value) * 1000)
  return Number.isNaN(date.getTime()) ? '未知时间' : date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function formatDuration(value) {
  const total = Math.max(0, Math.floor(Number(value || 0)))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const seconds = total % 60
  return [hours, minutes, seconds].map((part) => String(part).padStart(2, '0')).join(':')
}

function clearRefreshTimer() {
  if (!refreshTimer) return
  window.clearTimeout(refreshTimer)
  refreshTimer = 0
}

function nextRefreshDelay() {
  if (document.hidden) return HIDDEN_POLL_MS
  return Number(taskCounts.running || 0) + Number(taskCounts.waiting || 0) > 0 ? ACTIVE_POLL_MS : IDLE_POLL_MS
}

function scheduleRefresh() {
  if (isCompareView || disposed || busy.value) return
  clearRefreshTimer()
  refreshTimer = window.setTimeout(async () => {
    if (!busy.value && !loading.value) await refreshAll()
    scheduleRefresh()
  }, nextRefreshDelay())
}

function handleVisibilityChange() {
  scheduleRefresh()
}

watch(taskTab, () => { taskStatusTab.value = 'all' }, { flush: 'sync' })
watch(pageSize, async () => { page.value = 1; await refreshAll() })
watch([taskTab, taskStatusTab, origin, focus], async () => {
  page.value = 1
  taskItems.value = []
  selectedIds.clear()
  await refreshAll()
})

onMounted(async () => {
  if (isCompareView) return
  await loadConsole()
  if (disposed) return
  document.addEventListener('visibilitychange', handleVisibilityChange)
  scheduleRefresh()
})

onUnmounted(() => {
  disposed = true
  refreshGeneration += 1
  clearRefreshTimer()
  document.removeEventListener('visibilitychange', handleVisibilityChange)
})
</script>

<style scoped>
.selection-bar { padding: 12px 18px; background: var(--mm-primary-soft); border-radius: var(--mm-radius-md); }
.toolbar select, .pagination select { width: auto; min-height: 34px; }
.toolbar { flex-wrap: wrap; }
.task-center {
  display: grid;
  gap: 24px;
}

.task-results summary {
  cursor: pointer;
}

.task-results ul {
  max-height: 12rem;
  overflow: auto;
  overflow-wrap: anywhere;
  padding-inline-start: 1.25rem;
}

.panel-head,
.toolbar,
.qb-option-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
}

.eyebrow {
  margin: 0 0 6px;
  color: var(--mm-primary);
  font-size: 13px;
  font-weight: 600;
}

h1,
h2,
h3,
p {
  margin: 0;
}

h1 {
  font-size: 34px;
  font-weight: 650;
  letter-spacing: -0.3px;
}
.panel-head p,
.hint {
  margin-top: 8px;
  color: var(--mm-muted);
  line-height: 1.7;
}

.page-actions,
.bulk-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.service-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}

.service-card {
  position: relative;
  display: grid;
  align-content: start;
  min-height: 148px;
  padding: 22px;
  border-color: var(--mm-border);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.service-card span {
  color: var(--mm-muted);
  font-size: 14px;
  line-height: 1.35;
}

.service-card strong {
  display: block;
  margin-top: 12px;
  font-size: 28px;
  font-weight: 650;
  line-height: 1.16;
}

.service-card em {
  display: block;
  margin-top: 8px;
  color: var(--mm-primary);
  font-size: 15px;
  font-style: normal;
  font-weight: 500;
  line-height: 1.35;
}

.service-card em.on {
  color: var(--mm-primary);
}

.service-card em.warn {
  color: var(--mm-warning);
}

.service-card i {
  position: absolute;
  top: 28px;
  right: 26px;
  width: 14px;
  height: 14px;
  border-radius: 999px;
  background: var(--mm-primary);
  box-shadow: 0 0 0 10px var(--mm-primary-soft);
}

.service-card i.on {
  background: var(--mm-primary);
  box-shadow: 0 0 0 10px var(--mm-primary-soft);
}

.service-card i.warn {
  background: var(--mm-warning);
  box-shadow: 0 0 0 10px var(--mm-warning-soft);
}

.task-panel {
  --task-panel-gutter: 24px;
  overflow: hidden;
  padding: 0;
}

.panel-head {
  align-items: flex-start;
  padding: var(--task-panel-gutter);
}

.toolbar {
  align-items: center;
  padding: 16px var(--task-panel-gutter);
  border-top: 1px solid var(--mm-border);
}

.task-panel :deep(.task-table) {
  width: calc(100% - (var(--task-panel-gutter) * 2));
  margin: 0 var(--task-panel-gutter) var(--task-panel-gutter);
}

.segmented,
.state-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 4px;
  border: 1px solid var(--mm-border);
  border-radius: 12px;
  background: var(--mm-surface);
}

.segmented button,
.state-tabs button {
  min-height: 40px;
  padding: 0 16px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--mm-muted);
  font-weight: 600;
}

.segmented button.active,
.state-tabs button.active {
  background: var(--mm-card-bg);
  color: var(--mm-primary);
  box-shadow: var(--mm-shadow);
}

.state-tabs {
  margin: 0;
}

.state-tabs em {
  margin-left: 6px;
  font-style: normal;
}

.state-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  margin-right: 8px;
  border-radius: 999px;
  background: var(--mm-muted);
}

.state-dot.all {
  background: var(--mm-primary);
}

.state-dot.running,
.state-dot.failed {
  background: var(--mm-primary);
}

.state-dot.completed {
  background: var(--mm-success);
}

.empty {
  padding: 40px;
  color: var(--mm-muted);
  text-align: center;
}

.pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 18px 24px 24px;
  border-top: 1px solid var(--mm-border);
}

.form-grid,
.hardware-grid,
.provider-grid,
.chip-columns {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.config-warning {
  margin-bottom: 16px;
  padding: 14px 16px;
  border: 1px solid rgba(255, 47, 92, 0.36);
  border-radius: 8px;
  background: rgba(255, 47, 92, 0.08);
  color: var(--mm-primary);
  font-weight: 600;
  line-height: 1.6;
}

.translate-config-stack {
  display: grid;
  gap: 16px;
}

.translate-settings-section {
  display: grid;
  gap: 12px;
  padding: 16px;
  border: 1px solid var(--mm-border);
  border-radius: 10px;
  background: var(--mm-surface);
}

.translate-settings-section.llm-settings-section {
  border-color: color-mix(in srgb, var(--mm-primary) 34%, var(--mm-border));
  background: color-mix(in srgb, var(--mm-primary-soft) 42%, var(--mm-surface));
}

.translate-settings-section .section-head span {
  color: var(--mm-muted);
  font-size: 13px;
  line-height: 1.5;
}

.compute-settings {
  display: grid;
  gap: 16px;
}

.settings-section {
  display: grid;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-surface);
}

.compute-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.compute-section-head strong {
  font-size: 18px;
  font-weight: 650;
}

.compute-toggle {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  justify-self: start;
  min-height: 34px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--mm-text);
  font-weight: 650;
  white-space: nowrap;
}

.compute-toggle span {
  color: var(--mm-text);
  font-size: 15px;
}

.compute-toggle input {
  width: 22px;
  height: 22px;
  min-height: 22px;
  padding: 0;
  accent-color: var(--mm-primary);
}

.compact-grid {
  gap: 14px 20px;
}

.worker-connection-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  padding: 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
}

.worker-connection-summary.online {
  border-color: rgba(72, 190, 112, 0.42);
}

.worker-connection-summary.pairing {
  border-color: var(--mm-warning-border);
  background: var(--mm-warning-soft);
}

.worker-connection-summary div,
.worker-discovery-list button span {
  display: grid;
  gap: 4px;
}

.worker-connection-summary span,
.worker-discovery-list small,
.compute-section-head span {
  color: var(--mm-muted);
  font-size: 12px;
}

.worker-discovery-list {
  display: grid;
  gap: 8px;
}

.worker-discovery-list button {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
  text-align: left;
}

.worker-discovery-list button.active {
  border-color: var(--mm-primary);
  background: var(--mm-primary-soft);
}

.worker-discovery-list em {
  color: var(--mm-muted);
  font-size: 12px;
  font-style: normal;
  white-space: nowrap;
}

.pairing-input {
  display: grid;
  grid-template-columns: minmax(140px, 1fr) auto;
  gap: 10px;
}

.pairing-input input {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-weight: 700;
  letter-spacing: .2em;
}

.advanced-worker-settings {
  padding: 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-surface);
}

.advanced-worker-settings summary {
  cursor: pointer;
  color: var(--mm-muted);
  font-weight: 650;
}

.advanced-worker-settings[open] summary {
  margin-bottom: 14px;
}

.settings-section :deep(.mm-field) {
  min-width: 0;
}

.settings-section textarea {
  min-height: 64px;
}

.hardware-section .hardware-grid div {
  min-height: 82px;
  padding: 14px;
}

.hardware-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

input,
select,
textarea {
  min-height: 44px;
  width: 100%;
  padding: 0 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
}

textarea {
  padding-top: 10px;
}

input[type="checkbox"] {
  width: 22px;
  min-height: 22px;
  padding: 0;
}

.hardware-grid div,
.provider-grid button {
  min-height: 96px;
  padding: 16px;
  border: 1px solid var(--mm-border);
  border-radius: 14px;
  background: var(--mm-control-bg);
  text-align: left;
}

.hardware-grid span,
.provider-grid span {
  display: block;
  color: var(--mm-muted);
  font-size: 13px;
}

.hardware-grid strong,
.provider-grid strong {
  display: block;
  margin-top: 8px;
  font-weight: 650;
}

.provider-grid button.active {
  border-color: var(--mm-primary);
  background: var(--mm-primary-soft);
}

.ffmpeg-send-panel {
  display: grid;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-surface);
}

.section-head {
  display: grid;
  gap: 6px;
}

.section-head.compact {
  margin-bottom: 10px;
}

.section-head p {
  margin-top: 6px;
  color: var(--mm-muted);
  line-height: 1.6;
}

.ffmpeg-mode-cards {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.choice-card {
  display: grid;
  gap: 6px;
  min-height: 92px;
  padding: 16px;
  border: 1px solid var(--mm-border);
  border-radius: 8px;
  background: var(--mm-control-bg);
  color: var(--mm-text);
  text-align: left;
  cursor: pointer;
}

.choice-card.active {
  border-color: var(--mm-primary);
  background: var(--mm-primary-soft);
}

.choice-card strong {
  font-size: 16px;
  font-weight: var(--mm-font-weight-semibold);
  line-height: 1.25;
}

.choice-card span {
  color: var(--mm-muted);
  font-size: 13px;
  line-height: 1.45;
}

.ffmpeg-template {
  font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
}

.option-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 34px;
  margin: 8px 8px 0 0;
  padding: 0 12px;
  border: 1px solid var(--mm-border);
  border-radius: 999px;
  background: var(--mm-control-bg);
}

@media (max-width: 1100px) {
  .service-grid,
  .form-grid,
  .hardware-grid,
  .provider-grid,
  .ffmpeg-mode-cards,
  .chip-columns {
    grid-template-columns: 1fr;
  }

  .panel-head,
  .toolbar,
  .qb-option-head {
    display: grid;
  }

  .task-panel {
    --task-panel-gutter: 16px;
  }
}
</style>
