<template>
  <div class="scan-wrap">
    <LocaleSwitch float />
    <el-card class="scan-card" v-loading="loading">
      <template v-if="task">
        <div class="ok-icon" v-if="done">✓</div>
        <h2 style="margin:8px 0 4px">{{ task.activity_title }}</h2>
        <p class="dim" style="margin:0 0 12px">{{ t(task.action === 'take' ? '服装领取码' : '服装归还码') }}</p>

        <!-- 没参加这个活动的同学扫到码，多半是来帮忙发放的：不显示本人领取那块，
             直接给替同学登记 -->
        <p v-if="!task.need_attire" class="dim" style="margin:0">
          {{ t('您无需领取本活动的服装，可在下方替同学登记。') }}
        </p>
        <template v-else-if="!done">
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item :label="t('当前状态')">
              <el-tag size="small" :type="stateType">{{ stateText }}</el-tag>
            </el-descriptions-item>
            <el-descriptions-item v-if="task.taken_at" :label="t('领取时间')">
              {{ fmtDT(task.taken_at) }}
            </el-descriptions-item>
          </el-descriptions>

          <el-button :type="task.action === 'take' ? 'primary' : 'warning'" size="large"
                     style="width:100%;margin-top:16px"
                     :disabled="!canAct" :loading="submitting" @click="doScan">
            {{ actionText }}
          </el-button>
        </template>
        <el-result v-else icon="success" :title="t(task.action === 'take' ? '领取成功' : '归还成功')"
                   :sub-title="t(doneMsg)">
          <template #extra>
            <el-button @click="$router.push('/my')">{{ t('查看我的报名') }}</el-button>
          </template>
        </el-result>

        <!-- 替同学登记：现场常是一个人捧着一摞衣服替整组领、替整组还。
             只列这张码此刻能登记的人；组长的组员单独一组排在前面。
             默认收起只留一行标题，本人登记按钮才是这页的主角，点标题再展开 -->
        <div v-if="proxyOpts.length" class="proxy" data-test="attire-proxy">
          <button type="button" class="proxy-title" :aria-expanded="proxyOpen"
                  @click="proxyOpen = !proxyOpen">
            <span>{{ t('替同学登记') }}</span>
            <el-icon class="proxy-arrow" :class="{ open: proxyOpen }"><ArrowRight /></el-icon>
          </button>
          <div v-show="proxyOpen" class="proxy-body">
            <el-select v-model="proxySel" multiple filterable size="large"
                       :placeholder="t('选择同学（可多选）')" style="width:100%">
              <template v-if="mine.length">
                <el-option-group :label="t('我的组员')">
                  <el-option v-for="o in mine" :key="o.user_id" :value="o.user_id"
                             :label="optLabel(o)" />
                </el-option-group>
                <el-option-group :label="t('其他同学')">
                  <el-option v-for="o in others" :key="o.user_id" :value="o.user_id"
                             :label="optLabel(o)" />
                </el-option-group>
              </template>
              <el-option v-else v-for="o in others" :key="o.user_id" :value="o.user_id"
                         :label="optLabel(o)" />
            </el-select>
            <el-button :type="task.action === 'take' ? 'primary' : 'warning'" size="large"
                       style="width:100%;margin-top:12px"
                       :disabled="!proxySel.length" :loading="proxyBusy" @click="doProxy">
              {{ t('确认登记') }}
            </el-button>
          </div>
        </div>
      </template>
      <el-result v-else-if="!loading" icon="warning" :title="t('此码无效')"
                 :sub-title="t('请确认扫的是本次活动的服装码')" />
    </el-card>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ArrowRight } from '@element-plus/icons-vue'
import { api, fmtDT } from '../api'
import { auth } from '../store'
import { t } from '../i18n'
import LocaleSwitch from '../components/LocaleSwitch.vue'

const route = useRoute()
const router = useRouter()
const token = route.params.token
const task = ref(null)
const loading = ref(true)
const submitting = ref(false)
const done = ref(false)
const doneMsg = ref('')

const state = computed(() => {   // vuecheck: script-only
  const t = task.value
  if (!t) return 'none'
  if (!t.need_attire) return 'not_required'
  if (!t.active) return 'closed'
  if (t.action === 'take') return t.taken_at && !t.returned_at ? 'taken' : 'ready'
  if (!t.taken_at) return 'no_record'
  return t.returned_at ? 'returned' : 'ready'
})
const TEXT = {
  ready: '可以操作', taken: '您已领取，请按要求归还',
  returned: '您已归还', closed: '该服装码已关闭',
  not_required: '您在本活动的服装不由平台统一发放',
  no_record: '未查询到您的领取记录',
}
const stateText = computed(() => t(TEXT[state.value] || ''))
const stateType = computed(() => (
  { ready: 'success', taken: 'warning', returned: 'info' }[state.value] || 'danger'))
const canAct = computed(() => state.value === 'ready')
const actionText = computed(() => t(
  task.value?.action === 'take' ? '领取服装' : '归还服装'))

async function load() {
  loading.value = true
  try {
    task.value = await api.get(`/api/attire/task/${token}`, { silent: true })
    // 自己不用领的人来这页只为替同学登记，那块直接展开
    if (!task.value.need_attire) proxyOpen.value = true
  } catch { task.value = null } finally { loading.value = false }
}
onMounted(() => {
  if (!auth.user) {
    // 扫码的人多半还没登录：先带去登录，登完回到这张服装码
    router.replace({ path: '/login', query: { next: `/attire/${token}` } })
    return
  }
  load()
})

// 姓名按拼音排：库里没有中文排序规则，浏览器的 zh 排序就是拼音序
const byName = (a, b) => a.name.localeCompare(b.name, 'zh')
const proxyOpts = computed(() => [...(task.value?.proxy_options || [])].sort(byName))
const mine = computed(() => proxyOpts.value.filter(o => o.mine))
const others = computed(() => proxyOpts.value.filter(o => !o.mine))
const optLabel = o => (o.position ? `${o.name} · ${o.position}` : o.name)
const proxyOpen = ref(false)
const proxySel = ref([])
const proxyBusy = ref(false)

async function doProxy() {
  proxyBusy.value = true
  try {
    const d = await api.post(`/api/attire/scan/${token}/proxy`, { user_ids: proxySel.value })
    ElMessage.success(t(d.action === 'take' ? '已为 {0} 人登记领取' : '已为 {0} 人登记归还', [d.done]))
    // 提交前已被别人登记的几位：其余照登，这几位单独说一声
    if (d.skipped_text) ElMessage.warning(d.skipped_text)
    proxySel.value = []
    task.value = await api.get(`/api/attire/task/${token}`, { silent: true })
  } finally { proxyBusy.value = false }
}

async function doScan() {
  submitting.value = true
  try {
    const d = await api.post(`/api/attire/scan/${token}`)
    doneMsg.value = d.message
    done.value = true
    ElMessage.success(t(d.message))
  } finally { submitting.value = false }
}
</script>

<style scoped>
.scan-wrap { min-height: 100vh; display: flex; align-items: center;
             justify-content: center; padding: 20px; background: #f5f6f8; }
.scan-card { width: 100%; max-width: 420px; border-radius: 4px; text-align: center; }
.ok-icon { font-size: 44px; color: var(--el-color-success); line-height: 1; }
.foot { margin-top: 16px; line-height: 1.6; }
.proxy { margin-top: 24px; padding-top: 16px; border-top: 1px solid var(--el-border-color-lighter);
         text-align: left; }
.proxy-title { display: flex; align-items: center; justify-content: space-between; width: 100%;
               padding: 0; border: 0; background: none; cursor: pointer;
               font-size: 15px; color: var(--el-text-color-regular); }
.proxy-arrow { transition: transform .2s; }
.proxy-arrow.open { transform: rotate(90deg); }
.proxy-body { margin-top: 8px; }
</style>
