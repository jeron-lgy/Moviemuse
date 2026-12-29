import { computed, onMounted, onBeforeUnmount, reactive } from 'vue'
import { api } from '../../src/lib/api'
import { demoModels, demoStatus } from './demo'
import { activity, bytes, environment } from './presentation.mjs'

const demo = import.meta.env.DEV && new URLSearchParams(location.search).get('demo') === '1'

function request(path, method = 'GET') {
  return api('/api/worker/' + path, { method, skipAuthRedirect: true })
}

export function useWorker() {
  const worker = reactive({
    status: demo ? { ...demoStatus } : null,
    models: demo ? demoModels : null,
    error: '', modelError: '', notice: '', busy: {},
    connected: computed(() => Boolean(worker.status && !worker.error)),
    jobs: computed(() => (worker.status?.activities || []).map(activity)),
    health: computed(() => environment(worker.status || {}, worker.busy.scan)),
    refresh, loadModels, toggle, scan, install, modelAction, downloadAction, checkVersions, copy, diagnostics
  })
  let timer, toastTimer, statusRequest = 0, modelRequest = 0
  let started = false

  function notify(message) {
    worker.notice = message
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => { worker.notice = '' }, 5500)
  }

  async function loadModels() {
    if (demo) return
    const id = ++modelRequest
    try {
      const data = await request('models')
      if (id !== modelRequest) return
      worker.models = data
      worker.modelError = ''
    } catch (err) {
      if (id === modelRequest) worker.modelError = err.message
    }
  }

  async function refresh() {
    if (demo) return
    const id = ++statusRequest
    try {
      const data = await request('status')
      if (id !== statusRequest) return
      worker.status = data
      worker.error = ''
    } catch (err) {
      if (id === statusRequest) worker.error = err.message
      return
    }
    if (!started) {
      started = true
      scan(true)
      checkVersions('software', true)
      checkVersions('models', true)
    }
  }

  async function poll() {
    await refresh()
    if (timer !== null) timer = setTimeout(poll, 4000)
  }

  async function perform(key, operation, silent = false) {
    if (worker.busy[key] || !worker.connected) return
    if (demo) return notify('演示模式，操作不会修改本机文件或配置')
    worker.busy[key] = true
    try {
      await operation()
    } catch (err) {
      if (!silent) notify(err.message)
    } finally {
      worker.busy[key] = false
    }
  }

  async function toggle() {
    const enable = worker.status.compute_enabled === false
    if (demo) {
      worker.status.compute_enabled = enable
      return
    }
    await perform('toggle', async () => {
      const runtime = await request('runtime/' + (enable ? 'start' : 'stop'), 'POST')
      ++statusRequest
      Object.assign(worker.status, runtime)
      notify(enable ? '已恢复接单，积压的到期副本需在控制端确认' : '已暂停接单与副本清理，已接收的任务会继续处理')
    })
  }

  function scan(silent = false) {
    return perform('scan', async () => {
      const result = await request('readiness/scan', 'POST')
      worker.status.readiness = result
      if (!silent) notify('体检完成')
    }, silent)
  }

  function checkVersions(kind, silent = false) {
    return perform(kind, async () => {
      const path = kind === 'models' ? 'models/check-updates' : 'software-update/check'
      const result = await request(path + '?force=' + !silent, 'POST')
      if (kind === 'models') {
        if (worker.models && result.models) worker.models.models = result.models
      } else worker.status.software_update = result
      if (!silent) notify(kind === 'models' ? '模型版本检查结束' : '客户端版本检查结束')
    }, silent)
  }

  function install() {
    const size = bytes(worker.status.gpu_runtime?.estimated_download_bytes || 1240400000)
    if (!demo && !confirm(`将下载约 ${size} 的 NVIDIA 运行环境，安装后需要重启 MovieMuse Worker。是否继续？`)) return
    return perform('install', async () => {
      worker.status.gpu_runtime = await request('gpu-runtime/install', 'POST')
      notify('已开始安装 GPU 运行环境')
    })
  }

  function modelAction(model, action) {
    if (!demo && action === 'remove' && !confirm(`确定删除未启用模型 ${model.label} 的本机文件吗？`)) return
    if (!demo && action === 'update' && !confirm(`确定重新下载并更新 ${model.label} 吗？更新完成前会保留现有模型。`)) return
    return perform('modelAction', async () => {
      const path = 'models/' + encodeURIComponent(model.id)
      const result = action === 'remove' ? await request(path, 'DELETE') : await request(path + '/' + action, 'POST')
      if (action === 'verify') notify(result.verification?.valid ? '模型验证通过' : '模型验证未通过，请检查或修复模型')
      else if (action !== 'open-folder') notify(action === 'remove' ? '已删除本机模型' : '已提交下载请求')
      await loadModels()
    })
  }

  function downloadAction(job, action) {
    if (!demo && action === 'cancel' && !confirm(`确定取消 ${job.model_id} 下载并清理尚未完成的临时文件吗？`)) return
    return perform('download', async () => {
      await request(`model-downloads/${encodeURIComponent(job.id)}/${action}`, 'POST')
      await loadModels()
    })
  }

  async function copy(value, message) {
    try {
      await navigator.clipboard.writeText(String(value))
      notify(message || '已复制')
    } catch (err) {
      notify('复制失败，请手动复制')
    }
  }

  function diagnostics() {
    return perform('diagnostics', async () => {
      const data = await request('diagnostics')
      await copy(JSON.stringify(data, null, 2), '诊断信息已复制')
    })
  }

  onMounted(() => { if (!demo) poll() })
  onBeforeUnmount(() => {
    clearTimeout(toastTimer)
    clearTimeout(timer)
    timer = null
  })
  return worker
}
