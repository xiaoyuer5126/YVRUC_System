<!-- 学分认定（学生）：扫码登录志愿北京，把自己的志愿服务记录导进来，按本批次规则看达没达标。
     志愿北京的登录凭据不经过前端：扫码确认后，后端在同一个请求里取资料、比对、拉明细。 -->
<template>
  <div class="page" v-if="data">
    <h2>{{ t('学分认定') }}</h2>

    <el-empty v-if="data.state === 'not_open'" :description="t('学分认定暂未开放，开放时间由校青协统一通知。')" />
    <el-empty v-else-if="data.state === 'not_listed'"
              :description="t('您不在本次学分认定范围内，如有疑问请在右上角反馈志愿问题。')" />

    <template v-else>
      <el-alert v-if="ended" type="info" :closable="false" show-icon class="gap"
                :title="t('本次学分认定已结束。以下是你导入的记录，不能再修改。')" />
      <el-card shadow="never" class="gap">
        <template #header>
          <b>{{ data.batch.name }}</b>
          <span v-if="data.batch.deadline && !ended" class="dim head-note">
            {{ t('截止 {0}', [fmtDT(data.batch.deadline)]) }}
          </span>
        </template>
        <p class="dim">{{ t('导入志愿北京上的志愿服务记录，用于毕业学分认定。只读取记录，不会改动志愿北京上的任何数据。') }}</p>
        <div v-if="ruleText" class="line">{{ t('认定规则：{0}', [ruleText]) }}</div>
        <div v-if="data.bound && !data.imported_at" class="line ok">{{ t('已绑定志愿北京账号，可以导入记录。') }}</div>
        <div v-if="data.verdict" class="verdict">
          <el-tag v-if="data.verdict.passed" type="success" effect="dark" size="large">{{ t('已达标') }}</el-tag>
          <el-tag v-else type="warning" effect="dark" size="large">
            {{ t('未达标：还差 {0}。', [gapText]) }}
          </el-tag>
          <span class="dim">{{ t('计入 {0} 条，共 {1} 小时', [data.verdict.counted, data.verdict.hours]) }}</span>
        </div>
        <div v-if="!ended" class="btn-row actions">
          <el-button type="primary" @click="startScan">{{ t('扫码登录志愿北京') }}</el-button>
        </div>
      </el-card>

      <el-card v-if="data.imported_at || data.records.length" shadow="never">
        <template #header>
          <b>{{ t('志愿服务记录') }}</b>
          <span v-if="data.imported_at" class="dim head-note">{{ t('导入于 {0}', [fmtDT(data.imported_at)]) }}</span>
        </template>
        <p v-if="hasOutOfRange" class="dim">
          {{ t('服务日期不在 {0} 至 {1} 之间，不计入本次认定。', [data.batch.range_start, data.batch.range_end]) }}
        </p>
        <DataCards v-if="narrow" :rows="data.records" title-key="activity_name"
                   :fields="[{ key: 'org_name', label: t('主办组织'), hideEmpty: true },
                             { key: 'service_date', label: t('服务日期') },
                             { key: 'notes', label: t('备注'), hideEmpty: true }]">
          <template #title="{ row }">{{ row.activity_name || t('志愿北京未填活动名称') }}</template>
          <template #extra="{ row }"><b class="hours">{{ row.hours }}h</b></template>
          <template #field-service_date="{ row }">
            {{ dateText(row) }}<span v-if="row.merged > 1" class="dim">（{{ t('{0} 条合并', [row.merged]) }}）</span>
          </template>
          <template #body="{ row }"><CountTag :row="row" /></template>
        </DataCards>
        <el-table v-else :data="data.records">
          <el-table-column :label="t('活动名称')" min-width="220">
            <template #default="{ row }">
              <span v-if="row.activity_name">{{ row.activity_name }}</span>
              <span v-else class="dim">{{ t('志愿北京未填活动名称') }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('主办组织')" prop="org_name" min-width="180" />
          <el-table-column :label="t('服务日期')" width="130">
            <template #default="{ row }">
              <div>{{ dateText(row) }}</div>
              <div v-if="row.merged > 1" class="dim">{{ t('{0} 条合并', [row.merged]) }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('时长')" prop="hours" width="70" />
          <el-table-column :label="t('备注')" prop="notes" min-width="160" show-overflow-tooltip />
          <el-table-column :label="t('是否计入')" width="120">
            <template #default="{ row }"><CountTag :row="row" /></template>
          </el-table-column>
        </el-table>
        <p class="dim tail">{{ t('在本平台参加过、但这里没显示的活动，需等活动管理者将时长录入志愿北京。如确实与志愿北京记录不一致，请在右上角反馈校青协处理。') }}</p>
      </el-card>
    </template>

    <el-dialog v-model="qr.visible" :title="t('扫码登录志愿北京')" width="360" @closed="stopPoll">
      <div class="qr-box">
        <template v-if="qr.svg && !qr.expired">
          <img class="qr" :src="qrSrc" :alt="t('扫码登录志愿北京')" />
          <p class="dim">{{ t('用微信扫描下方二维码，在手机上确认登录。') }}</p>
          <el-button v-if="narrow" link type="primary" :href="qr.url" tag="a">{{ t('在本机打开') }}</el-button>
        </template>
        <el-button v-else-if="qr.expired" link type="primary" @click="newCode">
          {{ t('二维码已过期，点击重新生成。') }}
        </el-button>
        <el-skeleton v-else :rows="4" animated />
      </div>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, h, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox, ElTag } from 'element-plus'
import { api, fmtDT } from '../api'
import { useNarrow } from '../composables/useNarrow'
import DataCards from '../components/DataCards.vue'
import { t } from '../i18n'

const narrow = useNarrow()
const data = ref(null)
const load = async () => { data.value = await api.get('/api/credit/me') }
onMounted(load)

// 同一活动连着几天合成的一条：显示起止日期
const dateText = row => (row.service_end ? `${row.service_date} ~ ${row.service_end}` : row.service_date)

const ended = computed(() => data.value?.state === 'ended')
const hasOutOfRange = computed(() => data.value?.records.some(r => r.not_counted === '不在认定范围'))

const ruleText = computed(() => {
  const r = data.value?.batch?.rules
  if (!r) return ''
  const parts = []
  if (r.count.on) parts.push(t('活动数目不少于 {0} 个', [r.count.value]))
  if (r.hours.on) parts.push(t('总时长不少于 {0} 小时', [r.hours.value]))
  if (r.single.on) parts.push(t('单次不少于 {0} 小时的活动不少于 {1} 次', [r.single.hours, r.single.times]))
  return parts.join(t('；'))
})

// 还差什么：后端给数字，这里按界面语言拼
const gapText = computed(() => (data.value?.verdict?.gaps || []).map(([kind, n, h]) => (
  kind === 'count' ? t('{0} 个活动', [n])
    : kind === 'hours' ? t('{0} 小时', [n])
      : t('{0} 次单次不少于 {1} 小时的活动', [n, h]))).join(t('、')))

// 是否计入：计入的打勾，不计入的写原因（不在认定范围 / 待核实 / 已排除）
const CountTag = (props) => {
  const r = props.row
  return r.counted
    ? h(ElTag, { type: 'success', size: 'small', effect: 'light' }, () => t('计入'))
    : h(ElTag, { type: 'info', size: 'small', effect: 'plain' }, () => t(r.not_counted))
}

// —— 扫码 ——
const qr = ref({ visible: false, svg: '', url: '', expired: false })
const qrSrc = computed(() => 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(qr.value.svg))
let timer = null
let busy = false

async function startScan() {
  if (data.value.imported_at) {
    try {
      await ElMessageBox.confirm(t('重新导入将覆盖之前的明细。'), t('扫码登录志愿北京'),
                                 { type: 'warning' })
    } catch { return }
  }
  qr.value = { visible: true, svg: '', url: '', expired: false }
  newCode()
}

async function newCode() {
  stopPoll()
  qr.value.svg = ''
  qr.value.expired = false
  try {
    const d = await api.post('/api/credit/qr')
    qr.value.svg = d.svg
    qr.value.url = d.url
  } catch {
    qr.value.visible = false
    return
  }
  timer = setInterval(poll, 2000)
}

function stopPoll() {
  if (timer) clearInterval(timer)
  timer = null
}

async function poll() {
  if (busy) return
  busy = true
  try {
    const d = await api.post('/api/credit/qr/check', undefined, { silent: true })
    if (d.status === 'expired') {
      stopPoll()
      qr.value.expired = true
    } else if (d.status === 'done') {
      stopPoll()
      qr.value.visible = false
      data.value = d
      ElMessage.success(t('共导入 {0} 条记录，其中 {1} 条在认定范围内。', [d.total, d.in_range]))
    }
  } catch (e) {
    // 比对不通过、未实名、志愿北京连不上：停下轮询、关掉二维码，把后端那句话弹出来
    stopPoll()
    qr.value.visible = false
    if (e.message) ElMessage({ type: 'error', message: e.message, duration: 8000 })
  } finally {
    busy = false
  }
}

onBeforeUnmount(stopPoll)
</script>

<style scoped>
.gap { margin-bottom: 16px; }
.head-note { margin-left: 8px; }
.line { margin-top: 8px; }
.ok { color: var(--el-color-success); }
.verdict { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 12px; }
.actions { margin-top: 16px; }
.hours { font-size: 16px; color: var(--el-color-primary); }
.tail { margin-top: 12px; }
.qr-box { display: flex; flex-direction: column; align-items: center; gap: 8px; text-align: center; }
.qr { width: 240px; height: 240px; }
</style>
