<template>
  <div class="page" v-if="data">
    <h2>{{ t('我的志愿时长') }}</h2>
    <VbRegisterTip />
    <el-row :gutter="16" style="margin-bottom:16px">
      <el-col :span="8">
        <el-card shadow="never" class="stat">
          <div class="big">{{ totalHours }}</div>
          <div class="dim">{{ t('累计时长（小时）') }}</div>
          <div v-if="claimsTotal" class="dim">{{ t('其中校外补登 {0} 小时', [claimsTotal]) }}</div>
          <div v-if="data.records.some(r => r.party_school)" class="dim">{{ t('党校的时长不计入') }}</div>
        </el-card>
      </el-col>
      <el-col :span="8">
        <el-card shadow="never" class="stat">
          <div class="big">{{ data.locked }}</div>
          <div class="dim">{{ t('已锁定（小时）') }}</div>
        </el-card>
      </el-col>
      <el-col :span="8">
        <el-card shadow="never" class="stat">
          <div class="big">{{ data.records.length }}</div>
          <div class="dim">{{ t('参与活动数') }}</div>
        </el-card>
      </el-col>
    </el-row>
    <el-card shadow="never">
      <template #header><b>{{ t('时长明细') }}</b><span class="dim" style="margin-left:8px">{{ t('由负责人核准，展开一行可看当次活动的时长明细。') }}</span></template>
      <DataCards v-if="narrow" :rows="data.records" title-key="activity_title"
                 :fields="[{ key: 'created_at', label: t('记录时间'), format: fmtDT },
                           { key: 'appeal_deadline', label: t('申诉截止'),
                             format: fmtDT, hideEmpty: true }]"
                 :empty="t('参加活动并完成服务后，将会显示时长')">
        <template #extra="{ row }">
          <b style="font-size:16px;color:var(--el-color-primary)">{{ row.hours }}h</b>
        </template>
        <template #body="{ row }">
          <el-tag v-if="row.party_school" effect="plain" size="small">{{ t('党校') }}</el-tag>
          <el-tag :type="stateOf(row).type" effect="light" size="small">
            {{ stateOf(row).text }}
          </el-tag>
          <AppealTag :row="row" />
          <HoursParts :parts="row.parts" style="margin-top:8px" />
        </template>
        <template #actions="{ row }">
          <el-button v-if="canReconfirm(row)" size="small" type="primary"
                     :plain="!!row.confirmed_at" @click="openConfirm(row)">
            {{ t(confirmLabel(row)) }}
          </el-button>
          <el-button v-if="row.can_appeal" size="small" plain @click="openAppeal(row)">{{ t('时长有异议') }}</el-button>
        </template>
      </DataCards>
      <el-table v-else :data="data.records"
                :empty-text="t('参加活动并完成服务后，将会显示时长')">
        <el-table-column type="expand" width="30">
          <template #default="{ row }"><HoursParts :parts="row.parts" style="margin-left:30px" /></template>
        </el-table-column>
        <el-table-column :label="t('活动')" min-width="200">
          <template #default="{ row }">
            {{ row.activity_title }}
            <el-tag v-if="row.party_school" effect="plain" size="small"
                    style="margin-left:4px">{{ t('党校') }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column :label="t('时长（小时）')" width="110">
          <template #default="{ row }"><b>{{ row.hours }}</b></template>
        </el-table-column>
        <el-table-column :label="t('状态')" width="290">
          <template #default="{ row }">
            <el-tag :type="stateOf(row).type" effect="light">{{ stateOf(row).text }}</el-tag>
            <span v-if="canReconfirm(row) || row.can_appeal" class="dim" style="margin-left:8px">{{ t('截止 {0}', [fmtDT(row.appeal_deadline)]) }}</span>
            <AppealTag :row="row" />
          </template>
        </el-table-column>
        <el-table-column :label="t('记录时间')" width="180">
          <template #default="{ row }">{{ fmtDT(row.created_at) }}</template>
        </el-table-column>
        <el-table-column :label="t('操作')" width="200">
          <template #default="{ row }">
            <div class="btn-row">
              <el-button v-if="canReconfirm(row)" size="small" type="primary"
                         :plain="!!row.confirmed_at" @click="openConfirm(row)">
                {{ t(confirmLabel(row)) }}
              </el-button>
              <el-button v-if="row.can_appeal" size="small" plain @click="openAppeal(row)">{{ t('时长有异议') }}</el-button>
              <span v-if="!canReconfirm(row) && !row.can_appeal" class="dim">—</span>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 校外自行报名的活动单独一条账：没有场次、报名和签到，见后端 hours_claims -->
    <HoursClaims @total="claimsTotal = $event" />

    <el-dialog v-model="cf.visible"
               :title="t(cf.row?.pay_allowed ? '确认时长并选择报酬方式' : '确认时长')" width="480"
               :before-close="guardConfirm" @opened="guardConfirm.snap">
      <!-- 有可选的报酬方式时写明「先选再确认」：只写「确认无误」，志愿者看不出点开后还要选 -->
      <p v-if="cf.row?.pay_allowed" class="dim">{{ t('「{0}」本次服务共 {1} 小时。请在下方选择报酬方式，再点击「确认无误」；确认后无法再提出申诉，如有异议请先点击「时长有异议」；截止前仍可修改报酬方式。', [cf.row?.activity_title, cf.row?.hours]) }}</p>
      <p v-else class="dim">{{ t('「{0}」记 {1} 小时。确认后无法再提出申诉；如有异议，请先点击「时长有异议」。', [cf.row?.activity_title, cf.row?.hours]) }}</p>
      <!-- 整场统一选择：只选一次，这场活动的全部时长都跟着走 -->
      <!-- 先列每一段时长，再选报酬方式：看清这次记了哪些、多少，再决定怎么领 -->
      <template v-if="cf.row?.pay_allowed && cf.row?.pay_mode === 'whole'">
        <div v-for="(p, i) in cf.row.parts" :key="i" class="seg">
          <div class="seg-head">
            <span>{{ partName(p) }}</span>
            <span v-if="p.time" class="dim">{{ tTime(p.time) }}</span>
            <span v-if="p.position && p.position !== p.label" class="dim">{{ p.position }}</span>
            <b>{{ t('{0} 小时', [p.hours]) }}</b>
          </div>
        </div>
        <div class="dim" style="margin-top:12px">{{ t('报酬方式（本活动的全部时长统一选择）') }}</div>
        <el-radio-group v-model="cf.rewards.all" class="reward-pick">
          <el-radio value="hours" border>{{ t('志愿时长') }}</el-radio>
          <el-radio value="pay" border>{{ t('劳务') }}</el-radio>
        </el-radio-group>
        <div v-if="cf.row.choices[0]?.note" class="dim">{{ cf.row.choices[0].note }}</div>
      </template>
      <!-- 按岗位分别选择：开了劳务的岗位、培训彩排各选一次，计入它的手动加扣跟着它走 -->
      <template v-else-if="cf.row?.pay_allowed">
        <div class="dim" style="margin-bottom:8px">{{ t('报酬方式（选择劳务的部分不计入志愿时长）') }}</div>
        <div v-for="(b, i) in cfBlocks" :key="i" class="seg">
          <div v-for="(p, j) in b.parts" :key="j" class="seg-head">
            <span>{{ partName(p) }}</span>
            <span v-if="p.time" class="dim">{{ tTime(p.time) }}</span>
            <!-- 普通岗位的标签就是岗位名，不写第二遍 -->
            <span v-if="p.position && p.position !== p.label" class="dim">{{ p.position }}</span>
            <!-- 有计入这一项的手动加扣、调整时，数字写这一项的合计，下面一句拆开 -->
            <b v-if="!b.extras.length">{{ t('{0} 小时', [p.hours]) }}</b>
            <b v-else-if="j === 0">{{ t('{0} 小时', [b.total]) }}</b>
          </div>
          <div v-if="b.extras.length" class="dim">{{ breakdown(b) }}</div>
          <template v-if="b.key">
            <el-radio-group v-model="cf.rewards[b.key]" class="reward-pick">
              <el-radio value="hours" border>{{ t('志愿时长') }}</el-radio>
              <el-radio value="pay" border>{{ t('劳务') }}</el-radio>
            </el-radio-group>
            <div v-if="b.note" class="dim">{{ b.note }}</div>
          </template>
          <el-tag v-else size="small" effect="plain" type="success">{{ t('志愿时长') }}</el-tag>
        </div>
      </template>
      <template #footer>
        <el-button @click="cf.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="cf.busy" @click="submitConfirm">{{ t('确认无误') }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="dlg.visible" :title="t('时长有异议')" width="480"
               :before-close="guardAppeal" @opened="guardAppeal.snap">
      <p class="dim">{{ t('「{0}」当前记为 {1} 小时。请填写实际到岗、离岗时间，负责人核对后决定是否修改。', [dlg.row?.activity_title, dlg.row?.hours]) }}</p>
      <el-form label-width="88px">
        <el-form-item :label="t('申报时长')" required>
          <el-input-number v-model="dlg.hours" :min="0.5" :max="24" :step="0.5" />
          <span class="dim" style="margin-left:12px">{{ t('小时') }}</span>
        </el-form-item>
        <el-form-item :label="t('说明')" required>
          <el-input v-model="dlg.reason" type="textarea" :rows="3" maxlength="500"
                    show-word-limit
                    :placeholder="t('例：忘记签退，实际 17:30 离岗；或：14:00-15:00 临时协助搬运物资，不在岗')" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dlg.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="dlg.busy" @click="submitAppeal">{{ t('提交') }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, h, onMounted, ref } from 'vue'
import { ElMessage, ElTag, ElTooltip } from 'element-plus'
import { api, fmtDT } from '../api'
import { useNarrow } from '../composables/useNarrow'
import { useCloseGuard } from '../composables/closeGuard'
import DataCards from '../components/DataCards.vue'
import HoursParts from '../components/HoursParts.vue'
import HoursClaims from '../components/HoursClaims.vue'
import VbRegisterTip from '../components/VbRegisterTip.vue'
import { t, tReward, tTime } from '../i18n'

const narrow = useNarrow()
const data = ref(null)
const load = async () => { data.value = await api.get('/api/me/hours') }
onMounted(load)

// 累计 = 平台活动的时长 + 已通过的校外补登。补登单独一条账（见 HoursClaims），
// 这里只把它的合计加进来，明细仍在下面那一节里看
const claimsTotal = ref(0)
const totalHours = computed(
  () => Math.round(((data.value?.total || 0) + claimsTotal.value) * 10) / 10)

// 申诉状态标签：三种状态各一句话，鼠标悬停看老师的答复
const TYPES = { pending: 'info', accepted: 'success', rejected: 'danger' }
const AppealTag = (props) => {
  const a = props.row.appeal
  if (!a) return null
  const tag = h(ElTag, { size: 'small', effect: 'plain', type: TYPES[a.status],
                         style: 'margin-left:6px' },
                () => t('申诉{0}', [t(a.label)]))
  return a.reply
    ? h(ElTooltip, { content: a.reply, placement: 'top', popperClass: 'pre-tip' }, () => tag)
    : tag
}

/** 能不能点确认：没确认过就确认；确认过之后只有这笔账里有可选劳务的段，
 *  才有「改报酬方式」可做，没有就不再给按钮。 */
const canReconfirm = row => row.can_confirm && (!row.confirmed_at || row.pay_allowed)
// 有可选的报酬方式时按钮写明要选：只写「确认无误」看不出点开后还要选
const confirmLabel = row => (row.confirmed_at ? '改报酬方式'
  : row.pay_allowed ? '确认并选择报酬' : '确认无误')

const cf = ref({ visible: false, row: null, rewards: {}, busy: false })
const guardConfirm = useCloseGuard(() => ({ ...cf.value.rewards }))
function openConfirm(row) {
  // 每一处现在记的是什么：那一处里有一段是劳务就是劳务（同一处的段一起走）
  const rewards = {}
  for (const c of row.choices || []) {
    rewards[c.key] = row.parts.some(p => p.key === c.key && p.reward === 'pay') ? 'pay' : 'hours'
  }
  cf.value = { visible: true, row, rewards, busy: false }
}
const ADJUST = ['manual', 'override', 'appeal']
const partName = p => (p.label ? t(p.label) : t('手动补录'))
// 按岗位分别选择时一处一块：签到段在上，计入这一处的手动加扣与调整附在下面；
// 不能选的段各占一块，只记志愿时长
const cfBlocks = computed(() => {
  const row = cf.value.row
  if (!row) return []
  const notes = Object.fromEntries((row.choices || []).map(c => [c.key, c.note]))
  const out = []
  const byKey = {}
  // 按计入的那一项归组（unit）：那一项不能选劳务时 key 为空，计入它的扣时
  // 照样并进它，不单独成行。不计入任何一项的段各占一块
  for (const p of row.parts) {
    const g = p.unit || p.key
    if (!g) { out.push({ key: null, parts: [p], extras: [] }); continue }
    if (!byKey[g]) {
      byKey[g] = { key: null, note: '', parts: [], extras: [] }
      out.push(byKey[g])
    }
    const b = byKey[g]
    if (p.key && !b.key) { b.key = p.key; b.note = notes[p.key] || '' }
    b[ADJUST.includes(p.kind) && p.unit ? 'extras' : 'parts'].push(p)
  }
  for (const b of out) {
    // 指定到的那一项没有签到段（极少见）：调整段自己当标题行
    if (!b.parts.length) { b.parts = b.extras; b.extras = [] }
    b.total = round2([...b.parts, ...b.extras].reduce((s, p) => s + p.hours, 0))
  }
  return out
})
const APPEAL_PREFIX = '申诉改判：'
function round2(n) { return Math.round(n * 100) / 100 }
// 「其中服务 4 小时、手动添加 1 小时（提前到场布置）、申诉改判 1 小时」
function breakdown(b) {
  const items = [t('服务 {0} 小时', [round2(b.parts.reduce((s, p) => s + p.hours, 0))])]
  for (const p of b.extras) {
    const n = Math.abs(p.hours)
    if (p.kind === 'manual') {
      items.push(p.hours < 0 ? t('手动扣减 {0} 小时（{1}）', [n, p.label])
                             : t('手动添加 {0} 小时（{1}）', [n, p.label]))
    } else if (p.kind === 'appeal' && p.label.startsWith(APPEAL_PREFIX)) {
      // 申诉改判的说明是「申诉改判：采纳理由」：数字跟在「申诉改判」后面，理由放括号里
      items.push(t('申诉改判 {0} 小时（{1}）', [p.hours, p.label.slice(APPEAL_PREFIX.length)]))
    } else {
      items.push(t('{0} {1} 小时', [t(p.label), p.hours]))
    }
  }
  return t('其中{0}', [items.join(t('、'))])
}
async function submitConfirm() {
  const c = cf.value
  c.busy = true
  try {
    const d = await api.post(`/api/me/hours/${c.row.id}/confirm`, { choices: c.rewards })
    ElMessage.success(t('已确认：{0}', [tReward(d.reward_label)]))
    c.visible = false
    load()
  } finally { c.busy = false }
}

const dlg = ref({ visible: false, row: null, hours: 1, reason: '', busy: false })
const guardAppeal = useCloseGuard(() => [dlg.value.hours, dlg.value.reason])

function openAppeal(row) {
  dlg.value = { visible: true, row, hours: row.hours, reason: '', busy: false }
}

async function submitAppeal() {
  const d = dlg.value
  if (d.reason.trim().length < 5) return ElMessage.warning(t('请说明具体情况（不少于 5 个字）'))
  d.busy = true
  try {
    await api.post(`/api/me/hours/${d.row.id}/appeal`,
                   { claimed_hours: d.hours, reason: d.reason })
    ElMessage.success(t('已提交，负责人处理后将通知您'))
    d.visible = false
    load()
  } finally { d.busy = false }
}

// 还没核准（本人只当参考）→ 已核准待表态 / 已确认 → 已锁定，账结了
function stateOf(row) {
  const how = tReward(row.reward_label)
  if (row.locked) return { type: 'success', text: t('已锁定 · {0}', [how]) }
  if (row.approved && row.confirmed_at) return { type: 'success', text: t('已确认 · {0}', [how]) }
  if (row.approved) {
    return { type: 'warning',
             text: t(row.pay_allowed ? '已核准，请确认并选择报酬方式' : '已核准请确认，如有异议请申诉') }
  }
  return { type: 'info', text: t('待核准') }
}
</script>

<style scoped>
/* 报酬方式是这一步要做的选择：带边框的选项块，整块可点，手机上也好按 */
.reward-pick { display: flex; gap: 12px; margin: 4px 0 8px; }
.reward-pick :deep(.el-radio) { margin-right: 0; flex: 0 1 140px; }
.stat { text-align: center; border-radius: 4px; }
.big { font-size: 34px; font-weight: 700; color: var(--ruc-red); }
.seg { display: flex; flex-direction: column; gap: 4px; padding: 8px 0;
       border-top: 1px solid var(--el-border-color-lighter); }
.seg-head { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; font-size: 13px; }
.seg-head b { color: var(--el-color-primary); }
</style>
