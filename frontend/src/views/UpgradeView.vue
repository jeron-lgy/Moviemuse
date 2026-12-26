<template>
  <main class="review">
    <BaseCard>
      <h1>MovieMuse 升级核对</h1>
      <NoticeBanner>安全模式已开启，历史任务、自动派发和外部连接均已暂停。</NoticeBanner>
      <NoticeBanner v-if="error" tone="error">{{ error }}</NoticeBanner>
      <template v-if="review">
        <p v-if="review.forced">当前实例已强制启用安全模式。请保持测试数据独立，核对接收端、下载器和媒体挂载后再取消强制保护。</p>
        <template v-if="review.backup">
          <h2>升级前备份</h2>
          <code>/data/{{ review.backup }}</code>
          <h2>历史任务</h2>
          <p v-if="!review.pending.length">没有待处理任务。</p>
          <p v-else>下方最多列出 100 条待核对记录。请先确认原接收端已停派，并核对未入库的成品。</p>
          <ul>
            <li v-for="(count, status) in review.counts" :key="status">{{ status }} · {{ count }} 条</li>
          </ul>
          <table v-if="review.pending.length">
            <thead><tr><th>任务 ID</th><th>状态</th></tr></thead>
            <tbody><tr v-for="task in review.pending" :key="task.id"><td>{{ task.id }}</td><td>{{ task.status }}</td></tr></tbody>
          </table>
          <h2>确认后恢复</h2>
          <p>恢复时可能自动入库或移动旧媒体。确认备份、路径与任务归属后，将下方变量加入容器环境，关闭强制安全模式并重建容器。数据变化后需要重新核对。</p>
          <code>MOVIEMUSE_UPGRADE_APPROVAL={{ review.fingerprint }}</code>
        </template>
      </template>
      <BaseButton @click="logout">退出登录</BaseButton>
    </BaseCard>
  </main>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { api, postJson } from '../lib/api'
import { BaseButton, BaseCard, NoticeBanner } from '../components/ui'

const review = ref(null)
const error = ref('')
onMounted(async () => {
  try {
    review.value = (await api('/api/auth/me')).upgrade_review
    if (!review.value) window.location.replace('/dashboard')
  } catch (err) {
    error.value = err.message
  }
})
async function logout() {
  await postJson('/api/auth/logout', {})
  window.location.replace('/login')
}
</script>

<style scoped>
.review { width: min(780px, 100%); margin: var(--mm-space-6) auto; padding: var(--mm-space-4); line-height: 1.6; overflow-wrap: anywhere; }
h1 { font-size: 24px; margin: 0 0 var(--mm-space-4); }
h2 { font-size: 18px; margin-top: var(--mm-space-6); }
code { display: block; background: var(--mm-surface); padding: var(--mm-space-3); border-radius: var(--mm-radius-sm); user-select: all; }
table { width: 100%; text-align: left; }
th, td { padding: var(--mm-space-2); border-bottom: 1px solid var(--mm-border); }
button { margin-top: var(--mm-space-6); }
</style>
