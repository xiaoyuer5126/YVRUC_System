<template>
  <div class="page">
    <div class="page-head">
      <h2>{{ t('消息通知') }}</h2>
      <el-button @click="readAll" :disabled="!unread">{{ t('全部已读') }}</el-button>
    </div>
    <el-alert v-if="pendingAck" type="warning" :closable="false" show-icon class="ack-alert"
              :title="t('有 {0} 条通知需要您签收', [pendingAck])" />
    <!-- 电脑端两栏，新消息在前（从左到右、从上到下）；同一行的两张卡片等高，
         上下间距才处处一样 -->
    <div v-if="items.length" class="msg-list">
      <el-card v-for="n in items" :key="n.id" shadow="never" class="msg"
               :class="{ unread: !n.read, ack: n.need_ack && !n.acked_at,
                         clickable: n.page }"
               @click="openMessage(n)">
        <div class="row">
          <el-tag size="small" effect="plain" :type="tagType(n.template_key)">{{ tagLabel(n.template_key) }}</el-tag>
          <el-tag v-if="n.need_ack" size="small"
                  :type="n.acked_at ? 'success' : 'danger'"
                  :effect="n.acked_at ? 'plain' : 'dark'">
            {{ t(n.acked_at ? '已签收' : '需签收') }}
          </el-tag>
          <b class="msg-title">{{ n.title }}</b>
          <span class="dim time">{{ fmtDT(n.created_at) }}</span>
        </div>
        <!-- 管理者自己写的正文（data.linkify）里的网址变成可点的链接；别的通知正文里
             混着志愿者写的字，网址只显示不可点。拼成片段渲染，不把正文当 HTML -->
        <p class="content" style="white-space:pre-wrap"><template v-for="(seg, i) in bodySegments(n)" :key="i"><a v-if="seg.url" :href="seg.url" target="_blank" rel="noopener noreferrer" @click.stop>{{ seg.text }}</a><template v-else>{{ seg.text }}</template></template></p>
        <!-- 管理者发通知带的链接：企业微信卡片里点不了，在这里打开或复制 -->
        <div v-if="safeLinks(n).length" class="links" @click.stop>
          <div v-for="(l, i) in safeLinks(n)" :key="i" class="lk">
            <a class="open" :href="l.url" target="_blank" rel="noopener noreferrer">{{ l.name }} ↗</a>
            <el-button size="small" @click="copyLink(l.url)">{{ t('复制链接') }}</el-button>
          </div>
        </div>
        <!-- 管理者发通知带的附件：推送里带不了文件，在这里下载 -->
        <div v-if="n.data?.files?.length" class="files" @click.stop>
          <el-button v-for="f in n.data.files" :key="f.id" link type="primary" size="small"
                     @click="download(`/api/materials/${f.id}`)">
            <el-icon><Paperclip /></el-icon>&nbsp;{{ f.title }}
          </el-button>
        </div>
        <div v-if="n.need_ack" class="ack-bar" @click.stop>
          <template v-if="n.acked_at">
            <span class="dim">{{ t('已于 {0} 签收', [fmtDT(n.acked_at)]) }}</span>
          </template>
          <template v-else>
            <el-button type="primary" size="small" :loading="acking === n.id"
                       @click="ack(n)">{{ t('我已知悉') }}</el-button>
          </template>
        </div>
      </el-card>
    </div>
    <div v-if="hasMore" class="more">
      <el-button :loading="loadingMore" @click="loadMore">{{ t('加载更多') }}</el-button>
    </div>
    <el-empty v-if="!items.length" :description="t('暂无消息')" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Paperclip } from '@element-plus/icons-vue'
import { api, download, fmtDT } from '../api'
import { unreadState } from '../store'
import { t } from '../i18n'

const router = useRouter()

/** 点开一条：先标已读，再去它该去的地方。
 *
 * 去哪一页由后端按通知算好（n.page，规则见 msgcenter.page_for）。企业微信
 * 卡片的点击链接出自同一份规则，站内和企业微信里点同一条不会各去各的。
 */
async function openMessage(n) {
  // 正在选正文里的字（想复制）时不跳页
  const picking = !!window.getSelection?.()?.toString()
  if (!n.read) {
    n.read = true
    unreadState.count = Math.max(0, unreadState.count - 1)
    api.post(`/api/me/notifications/${n.id}/read`, {}, { silent: true })
      .catch(() => { n.read = false })
  }
  if (n.page && !picking) router.push(n.page)
}

// 只有管理者自己写的正文才把网址变成链接（后端发通知时打 data.linkify）：
// 申诉理由、反馈这类拼进志愿者原话的通知，网址照原样显示，不给人点
function bodySegments(n) {
  return n.data?.linkify ? splitUrls(n.content) : [{ text: n.content || '' }]
}

// 网址认到空白或中文标点为止，末尾的英文句读不算进去
const URL_RE = /https?:\/\/[^\s，。；、！？）」】《》<>"']+/gi
function splitUrls(text) {
  const out = []
  let last = 0
  for (const m of (text || '').matchAll(URL_RE)) {
    const url = m[0].replace(/[.,;:!?)]+$/, '')
    if (m.index > last) out.push({ text: text.slice(last, m.index) })
    out.push({ text: url, url })
    last = m.index + url.length
  }
  if (last < (text || '').length) out.push({ text: text.slice(last) })
  return out
}

// 只认 http/https：后端发的时候已经校验过，这里再挡一道
function safeLinks(n) {
  return (n.data?.links || []).filter(l => /^https?:\/\//i.test(l.url || ''))
}

async function copyLink(url) {
  try {
    await navigator.clipboard.writeText(url)
  } catch {
    // 企业微信内置浏览器等不给剪贴板接口的，退回到选中文本复制
    const ta = document.createElement('textarea')
    ta.value = url
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    ta.remove()
    if (!ok) { ElMessage.warning(t('复制失败，请长按链接复制')); return }
  }
  ElMessage.success(t('已复制'))
}

const items = ref([])
const unread = computed(() => unreadState.count)
const pendingAck = ref(0)
const acking = ref('')
const page = ref(1)
const hasMore = ref(false)
const loadingMore = ref(false)
const SIZE = 20

const TAGS = {
  signup_success: ['success', '报名成功'],
  waitlist_queued: ['warning', '进入候补'],
  waitlist_promoted: ['danger', '候补转正'],
  waitlist_confirmed: ['success', '转正成功'],
  waitlist_closed: ['info', '未能递补'],
  application_accepted: ['success', '录取通知'],
  application_rejected: ['info', '报名结果'],
  assignment: ['primary', '岗位分配'],
  leader_appointed: ['primary', '组长任命'],
  activity_changed: ['warning', '活动变更'],
  activity_finished: ['info', '活动结束'],
  checkin_reminder: ['info', '签到提醒'],
  checkin_open: ['info', '签到提醒'],
  walkin_added: ['primary', '已补招'],
  walkin_recorded: ['info', '已补录'],
  hours_approved: ['success', '时长核准'],
  hours_locked: ['success', '时长确认'],
  ack_reminder: ['warning', '待签收提醒'],
  library_new: ['primary', '活动资料'],
  test_notify: ['info', '测试通知'],
  custom: ['info', '通知'],
}
const tagType = k => TAGS[k]?.[0] || 'info'
const tagLabel = k => t(TAGS[k]?.[1] || '通知')

function apply(d) {
  unreadState.count = d.unread
  pendingAck.value = d.pending_ack
  hasMore.value = d.has_more
}

async function load() {
  const d = await api.get(`/api/me/notifications?page=1&size=${SIZE}`)
  page.value = 1
  items.value = d.items
  apply(d)
}
onMounted(load)

/** 接着往下翻一页。翻的过程中来了新通知，后面的会整体往后挪一位，
 * 下一页开头就会是已经显示过的那条：按 id 去重 */
async function loadMore() {
  loadingMore.value = true
  try {
    const d = await api.get(`/api/me/notifications?page=${page.value + 1}&size=${SIZE}`)
    page.value += 1
    const seen = new Set(items.value.map(n => n.id))
    items.value.push(...d.items.filter(n => !seen.has(n.id)))
    apply(d)
  } finally { loadingMore.value = false }
}

// 下面两个只改本地已加载的那几条，不重新拉：重拉会把翻过的页收回第一页
async function readAll() {
  await api.post('/api/me/notifications/read-all')
  items.value.forEach(n => { n.read = true })
  unreadState.count = 0
}

async function ack(n) {
  acking.value = n.id
  try {
    const d = await api.post(`/api/me/notifications/${n.id}/ack`)
    ElMessage.success(t('签收成功'))
    if (!n.read) unreadState.count = Math.max(0, unreadState.count - 1)
    n.read = true
    n.acked_at = d.acked_at
    pendingAck.value = Math.max(0, pendingAck.value - 1)
  } finally { acking.value = '' }
}
</script>

<style scoped>
.ack-alert { margin-bottom: 12px; }
.msg-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
@media (max-width: 860px) {
  .msg-list { grid-template-columns: minmax(0, 1fr); }
}
.msg { border-radius: 4px; }
.msg.unread { border-left: 3px solid var(--el-color-primary); }
.msg.ack { border-left: 3px solid var(--el-color-danger); }
.ack-bar {
  display: flex; align-items: center; gap: 12px;
  margin-top: 12px; padding-top: 10px;
  border-top: 1px dashed var(--el-border-color);
}
.row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.msg-title { flex: 1; min-width: 0; }
.time { margin-left: auto; white-space: nowrap; }
.msg.clickable { cursor: pointer; }
.msg.clickable:hover { box-shadow: 0 2px 12px rgba(0, 0, 0, .08); }
/* 手机上一行放不下「类型 + 标题 + 时间」：标题整条落到第二行，
   第一行只留类型标签和时间 */
@media (max-width: 700px) {
  .msg-title { order: 9; flex: 0 0 100%; margin-top: 4px; line-height: 1.5; }
}
.more { display: flex; justify-content: center; margin-top: 12px; }
.files { display: flex; flex-wrap: wrap; gap: 4px 12px; margin-top: 8px; }
.content { margin: 8px 0 0; color: #606266; line-height: 1.6; font-size: 13.5px; word-break: break-word; }
.content a { color: var(--el-color-primary); word-break: break-all; }
.links { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; cursor: default; }
.lk { display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 4px;
      background: var(--el-fill-color-light); }
.lk .open { flex: 1; min-width: 0; color: var(--el-color-primary); text-decoration: none;
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13.5px; }
</style>
