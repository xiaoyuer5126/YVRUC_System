<template>
  <div class="page">
    <h2>{{ t('我的报名') }}</h2>

    <!-- 窄屏：一条报名一张卡；表格在手机上要么横滑要么挤成一条线 -->
    <div v-if="narrow" v-loading="loading" class="mob-list">
      <div v-for="row in sorted" :key="row.id" class="mob-card"
           :class="{ 'row-hot': hot(row), out: isCheckout(row) }">
        <!-- 现在就能签的那一行排在最上面，顶上写明能签什么，按钮通栏 -->
        <div v-if="hot(row)" class="hot-label">{{ t(isCheckout(row) ? '现在可以签退' : '现在可以签到') }}</div>
        <div class="mob-head">
          <b class="title" @click="$router.push('/activity/' + row.activity.id)">
            {{ row.activity.title }}
          </b>
          <EnrollStatusTag :row="row" />
          <el-tag v-if="row.status === 'enrolled' && row.list_locked" size="small" type="info">{{ t('名单已确认') }}</el-tag>
        </div>
        <div class="dim">{{ row.activity.location }}</div>
        <div class="mob-line">
          <el-tag v-if="row.shift.attached" size="small" effect="dark"
                  :type="row.shift.kind === 'training' ? 'success' : 'warning'">
            {{ t(row.shift.kind_label) }}
          </el-tag>
          {{ row.shift.display_name }} · {{ tTime(row.shift.time_text) }}
        </div>
        <div v-if="(row.shift.periods || []).length > 1 && row.status === 'enrolled'"
             class="dim">
          <el-tag v-for="p in row.shift.periods" :key="p.id" size="small" effect="plain"
                  :type="p.checked_out ? 'success' : p.checked_in ? 'warning' : 'info'"
                  style="margin:0 4px 4px 0">
            {{ tTime(p.text) }} · {{ t(p.checked_out ? '已签退' : p.checked_in ? '已签到' : '未签到') }}
          </el-tag>
        </div>
        <div v-if="row.shift.attached" class="dim">{{ t('随岗位的报名产生') }}
          <el-tag v-if="row.excused" size="small" type="info" effect="plain">{{ t('已请假') }}</el-tag>
        </div>
        <div v-if="row.position" class="mob-line">
          <!-- 普通岗位的名字已经写在上面那行；统一分配才另外写分到了哪个岗位 -->
          <el-tag v-if="row.shift.needs_assign" size="small" effect="plain">{{ row.position.is_placeholder ? t('待分配') : row.position.name }}</el-tag>
          <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark">{{ t('组长') }}</el-tag>
          <span v-if="row.position.location" class="dim"> {{ row.position.location }}</span>
        </div>
        <!-- 培训/彩排不分岗位，这一行写它在哪；没填地点用活动地点，同活动页 -->
        <template v-else-if="row.shift.attached">
          <div v-if="attachedPlace(row)" class="dim">{{ attachedPlace(row) }}</div>
        </template>
        <div v-else-if="row.status === 'enrolled'" class="dim">{{ t('岗位待分配') }}</div>
        <div v-if="row.is_leader && row.leader_task" class="dim">{{ t('组长任务：{0}', [row.leader_task]) }}</div>
        <div class="mob-line">
          <span class="dim">{{ t('岗位调剂：') }}</span>
          <template v-if="isActive(row) && !row.shift.attached">
            <el-tag size="small" effect="plain"
                    :type="row.allow_reassign ? 'success' : 'info'">
              {{ t(row.allow_reassign ? '接受调剂' : '不接受调剂') }}
            </el-tag>
            <el-button size="small" link type="primary"
                       @click="toggleReassign(row)">{{ t('修改') }}</el-button>
          </template>
          <span v-else class="dim">—</span>
          <template v-if="row.status === 'enrolled'">
            <span class="dim" style="margin-left:12px">{{ t('签到：') }}</span>
            <CheckinStatusTag :row="row" />
          </template>
        </div>
        <div v-if="waitText(row)" class="wait-line">{{ waitText(row) }}</div>
        <el-button v-if="hot(row)" class="hot-btn" :loading="signNow.busy"
                   :type="isCheckout(row) ? 'warning' : 'primary'"
                   @click="openCheckin(row)">{{ hotButtonText(row) }}</el-button>
        <div class="mob-actions">
          <el-button v-if="row.contact_group_qr" size="small" plain
                     @click="showQr(row)">{{ t('查看联络群') }}</el-button>
          <el-button v-if="canExcuse(row)" size="small" plain
                     :type="row.excused ? 'primary' : 'warning'"
                     @click="excuse(row)">{{ t(row.excused ? '销假' : '请假') }}</el-button>
          <el-button v-if="row.position_group_qr" size="small" plain
                     @click="showPosQr(row)">{{ t('岗位群') }}</el-button>
          <el-button v-if="row.is_leader" size="small" type="warning" plain
                     @click="openTeam(row)">{{ t('组员名单') }}</el-button>
          <el-button v-if="row.status === 'pending_confirm'" size="small" type="primary"
                     @click="confirm(row)">{{ t('确认转正') }}</el-button>
          <el-button v-else-if="row.status === 'applied'" size="small" type="danger" plain
                     @click="withdraw(row)">{{ t('撤回申请') }}</el-button>
          <el-button v-else-if="row.active !== false && isActive(row) && !row.shift.attached && !started(row)"
                     size="small" type="danger" plain @click="cancel(row)">
            {{ t(row.status === 'waitlisted' ? '退出候补' : '退选') }}
          </el-button>
        </div>
      </div>
      <el-empty v-if="!rows.length && !loading" :description="t('还没有报名记录')" />
    </div>

    <el-table v-else :data="sorted" style="width:100%" v-loading="loading">
      <el-table-column :label="t('活动')" min-width="260">
        <template #default="{ row }">
          <b class="title" @click="$router.push('/activity/' + row.activity.id)">
            {{ row.activity.title }}
          </b>
          <div class="dim">{{ row.activity.location }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('岗位 / 时段')" min-width="240">
        <template #default="{ row }">
          <el-tag v-if="row.shift.attached" size="small" effect="dark"
                  :type="row.shift.kind === 'training' ? 'success' : 'warning'">
            {{ t(row.shift.kind_label) }}
          </el-tag>
          {{ row.shift.display_name }}{{ t('（{0}）', [tTime(row.shift.time_text)]) }}
          <div v-if="row.shift.attached" class="dim">{{ t('随岗位的报名产生') }}
            <el-tag v-if="row.excused" size="small" type="info" effect="plain">{{ t('已请假') }}</el-tag>
          </div>
          <!-- 有几个时段的岗位：逐段列出签到状态，宽屏窄屏一样 -->
          <div v-if="(row.shift.periods || []).length > 1 && row.status === 'enrolled'"
               class="dim">
            <el-tag v-for="p in row.shift.periods" :key="p.id" size="small" effect="plain"
                    :type="p.checked_out ? 'success' : p.checked_in ? 'warning' : 'info'"
                    style="margin:4px 4px 0 0">
              {{ tTime(p.text) }} · {{ t(p.checked_out ? '已签退' : p.checked_in ? '已签到' : '未签到') }}
            </el-tag>
          </div>
          <div v-if="row.position">
            <!-- 普通岗位的名字已经写在上面那行；统一分配才另外写分到了哪个岗位 -->
          <el-tag v-if="row.shift.needs_assign" size="small" effect="plain">{{ row.position.is_placeholder ? t('待分配') : row.position.name }}</el-tag>
            <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark">{{ t('组长') }}</el-tag>
            <!-- 时段跟上面那行重复：这里只留岗位地点（手机端也是这么显示的） -->
            <span v-if="row.position.location" class="dim"> {{ row.position.location }}</span>
          </div>
          <template v-else-if="row.shift.attached">
            <div v-if="attachedPlace(row)" class="dim">{{ attachedPlace(row) }}</div>
          </template>
          <div v-else-if="row.status === 'enrolled'" class="dim">{{ t('岗位待分配') }}</div>
          <div v-if="row.is_leader && row.leader_task" class="dim">{{ t('组长任务：{0}', [row.leader_task]) }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('岗位调剂')" width="120">
        <template #default="{ row }">
          <!-- 状态归状态、操作归操作：点标签切换太隐蔽，也容易误触 -->
          <template v-if="isActive(row) && !row.shift.attached">
            <el-tag size="small" effect="plain"
                    :type="row.allow_reassign ? 'success' : 'info'">
              {{ t(row.allow_reassign ? '接受调剂' : '不接受调剂') }}
            </el-tag>
            <el-tooltip placement="top"
                        :content="t('仅在名额不足时可能调整至有空缺的岗位，负责人可查看您的意愿')">
              <el-button size="small" link type="primary"
                         @click="toggleReassign(row)">{{ t('修改') }}</el-button>
            </el-tooltip>
          </template>
          <span v-else class="dim">—</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('状态')" width="150">
        <template #default="{ row }">
          <EnrollStatusTag :row="row" />
          <el-tag v-if="row.status === 'enrolled' && row.list_locked" size="small" type="info">{{ t('名单已确认') }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('签到')" width="120">
        <template #default="{ row }">
          <CheckinStatusTag v-if="row.status === 'enrolled'" :row="row" />
          <span v-else class="dim">—</span>
          <div v-if="waitText(row)" class="dim">{{ waitText(row) }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('操作')" width="225" fixed="right">
        <template #default="{ row }">
          <div class="btn-row">
            <el-button v-if="signAction(row)" size="small"
                       :type="isCheckout(row) ? 'warning' : 'primary'"
                       @click="openCheckin(row)">{{ signAction(row) }}</el-button>
            <el-button v-if="row.contact_group_qr" size="small" plain
                       @click="showQr(row)">{{ t('查看联络群') }}</el-button>
            <el-button v-if="canExcuse(row)" size="small" plain
                       :type="row.excused ? 'primary' : 'warning'"
                       @click="excuse(row)">{{ t(row.excused ? '销假' : '请假') }}</el-button>
            <el-button v-if="row.position_group_qr" size="small" plain
                       @click="showPosQr(row)">{{ t('岗位群') }}</el-button>
            <el-button v-if="row.is_leader" size="small" type="warning" plain
                       @click="openTeam(row)">{{ t('组员名单') }}</el-button>
            <el-button v-if="row.status === 'pending_confirm'" size="small" type="primary"
                       @click="confirm(row)">{{ t('确认转正') }}</el-button>
            <el-button v-else-if="row.status === 'applied'" size="small" type="danger" plain
                       @click="withdraw(row)">{{ t('撤回申请') }}</el-button>
            <el-button v-else-if="row.active !== false && isActive(row) && !row.shift.attached && !started(row)"
                       size="small" type="danger" plain @click="cancel(row)">
              {{ t(row.status === 'waitlisted' ? '退出候补' : '退选') }}
            </el-button>
          </div>
        </template>
      </el-table-column>
    </el-table>

    <el-alert type="info" :closable="false">
      <p style="margin:0;font-size:12.5px;line-height:1.6">{{ t('退选规则：每个岗位会按设定的时间自动确认名单，负责人也可能提前确认；名单确认后退出岗位会被记录一次。') }}</p>
    </el-alert>

    <GroupQrDialog ref="groupQr" />

    <ScanCheckinDialog v-model="scanVisible" :action="scanLabel" @done="onChecked" />

    <el-dialog v-model="teamDlg.visible" :title="t('组员名单 · {0}', [teamDlg.data?.scope || ''])"
               width="560">
      <p class="dim">
        {{ t('{0} · {1}。联系方式仅用于本次活动的联络，请勿他用；', [teamDlg.data?.activity_title, tTime(teamDlg.data?.time_text)]) }}<b>{{ t('每次查看都会记入审计') }}</b>{{ t('。') }}
      </p>
      <DataCards v-if="narrow" :rows="teamDlg.data?.members || []" title-key="name"
                 :fields="[{ key: 'position', label: t('岗位') },
                           { key: 'college', label: t('学院') },
                           { key: 'phone', label: t('手机') },
                           { key: 'wechat', label: t('微信') }]"
                 :empty="t('本组暂无组员')">
        <template #extra="{ row }">
          <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark">{{ t('组长') }}</el-tag>
        </template>
      </DataCards>
      <el-table v-else :data="teamDlg.data?.members || []" size="small">
        <el-table-column :label="t('姓名')" width="110">
          <template #default="{ row }">
            {{ row.name }}
            <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark">{{ t('组长') }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="position" :label="t('岗位')" min-width="110" />
        <el-table-column prop="college" :label="t('学院')" min-width="120" />
        <el-table-column prop="phone" :label="t('手机')" width="130" />
        <el-table-column prop="wechat" :label="t('微信')" min-width="110" />
      </el-table>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { geoSign, hhmm, refreshSignNow, signButtonText, signNow } from '../composables/signNow'
import { useNarrow } from '../composables/useNarrow'
import EnrollStatusTag from '../components/EnrollStatusTag.vue'
import CheckinStatusTag from '../components/CheckinStatusTag.vue'
import GroupQrDialog from '../components/GroupQrDialog.vue'
import ScanCheckinDialog from '../components/ScanCheckinDialog.vue'
import DataCards from '../components/DataCards.vue'
import { toggleExcuse } from '../composables/excuse'
import { t, tTime } from '../i18n'

const narrow = useNarrow()
const rows = ref([])
const loading = ref(false)
const teamDlg = ref({ visible: false, data: null })
const groupQr = ref(null)
const scanVisible = ref(false)
const scanLabel = ref('签到')   // 这轮扫的是签到还是签退，弹窗照着它说话；传中文原句，弹窗里再翻

/** 这一行现在点一下签得成什么：后端给的 checkin.action（checkin / checkout /
 *  wait），和悬浮球是同一份判定（见后端 checkin.self_sign）。
 *
 *  码不在这里：接口只回状态（见后端 me._checkin_state），真正的凭据是现场
 *  扫出来的。所以扫码模式下按钮只负责调起扫一扫，点它本身签不了到——否则
 *  躺在床上也能点，动态码那道防线就白设了。 */
const actionOf = row => (row.status === 'enrolled' ? row.checkin?.action : null)
const hot = row => ['checkin', 'checkout'].includes(actionOf(row))

function signAction(row) {
  const a = actionOf(row)
  if (a === 'checkin') return t('签到')
  return a === 'checkout' ? t('签退') : ''
}

// 这一下点的是签退：按钮换成警告色，弹窗标题也跟着说签退
const isCheckout = row => actionOf(row) === 'checkout'

/** 手机上通栏的那个按钮：定位签到 / 定位签退 / 扫码签到 / 扫码签退 */
const hotButtonText = row => signButtonText({ action: actionOf(row), method: row.checkin?.method })

/** 刚签到、还签不了退：「13:52 已签到，14:02 起可签退」，不放按钮。
 *  服务端十分钟内不认签退（防手滑，见 config.CHECKOUT_MIN_GAP_MINUTES）。 */
function waitText(row) {
  if (actionOf(row) !== 'wait') return ''
  return t('{0} 已签到，{1} 起可签退', [hhmm(row.checkin_at), hhmm(row.checkin?.checkout_from)])
}

// 能签的排最上，等着签退的其次，其余照接口给的顺序
const rank = row => (hot(row) ? 0 : actionOf(row) === 'wait' ? 1 : 2)
const sorted = computed(() => [...rows.value].sort((a, b) => rank(a) - rank(b)))

// 扫还是定，由后端说了算（_checkin_state 的 method）：同一场次里有的岗位
// 现场有码可扫，有的岗位（散在校门口、看台这种）就只能靠定位。
async function openCheckin(row) {
  if (row.checkin?.method === 'geo') {
    if (await geoSign(row.id, actionOf(row))) await load()
    return
  }
  // 这一轮是签到还是签退：弹窗的标题和「正在…」都得跟着走
  scanLabel.value = isCheckout(row) ? '签退' : '签到'
  scanVisible.value = true
}

// 成功提示由扫码弹窗自己发（带服务端的原话），这里只管把状态刷成已到岗
async function onChecked() {
  refreshSignNow()
  await load()
}

function showQr(row) {
  groupQr.value.open({ qr: row.contact_group_qr, title: row.activity.title })
}

// 岗位群：按他现在所在的岗位给，调走了就是新岗位的群
function showPosQr(row) {
  groupQr.value.open({ posQr: row.position_group_qr, posLabel: row.position_label,
                       title: row.activity.title })
}

// 组长看本组组员的联系方式。范围是同一岗位组，后端每次查看都留痕。
async function openTeam(row) {
  teamDlg.value = { visible: true, data: null }
  teamDlg.value.data = await api.get(`/api/me/enrollments/${row.id}/team`)
}

function isActive(r) {
  return ['enrolled', 'waitlisted', 'pending_confirm'].includes(r.status)
}
// 开始之后后端不再收退选，按钮也不摆出来
function started(r) {
  return !!r.shift.start_time && new Date(r.shift.start_time.replace(' ', 'T')) <= new Date()
}

/** 培训/彩排的地点：没单独填就是活动地点，和活动页的培训条一样 */
function attachedPlace(r) {
  return r.shift.location || r.activity.location || ''
}
// 培训/彩排请假：开始之后后端不再收（到没到现场说了算），按钮也不摆
function canExcuse(r) {
  return r.shift.attached && r.status === 'enrolled' && !started(r)
}
async function excuse(row) {
  const s = { enrollmentId: row.id, name: row.shift.name, kind_label: row.shift.kind_label,
              time_text: row.shift.time_text, excused: row.excused }
  if (await toggleExcuse(s)) load()
}


async function load() {
  loading.value = true
  try { rows.value = await api.get('/api/me/enrollments') } finally { loading.value = false }
}
onMounted(load)

async function withdraw(row) {
  await ElMessageBox.confirm(t('撤回后可以重新申请。确定撤回吗？'), t('撤回申请'), { type: 'warning' })
  await api.del(`/api/activities/${row.activity.id}/apply`)
  ElMessage.success(t('已撤回申请'))
  load()
}

async function confirm(row) {
  const d = await api.post(`/api/activities/enrollments/${row.id}/confirm-promotion`)
  ElMessage.success(t(d.message))
  load()
}

async function toggleReassign(row) {
  const d = await api.patch(`/api/activities/enrollments/${row.id}/reassign-pref`,
                            { allow_reassign: !row.allow_reassign })
  row.allow_reassign = d.allow_reassign
  ElMessage.success(t(d.allow_reassign ? '已设为接受岗位调剂' : '已设为不接受岗位调剂'))
}

async function cancel(row) {
  // 锁定状态按时刻算（后端 position_locked）：页面可能是几分钟前打开的，
  // 跨过自动锁定时刻后那句「退出会被记录一次」就漏了。点之前重取一次
  let fresh = row
  try {
    const list = await api.get('/api/me/enrollments')
    fresh = list.find(r => r.id === row.id) || row
  } catch { /* 取不到就按页面上这份算，服务端仍会按锁后的规矩处理 */ }
  const locked = fresh.status === 'enrolled' && fresh.list_locked
  await ElMessageBox.confirm(
    t(locked ? '名单已确认，此时退出会被记录一次。确定退出吗？' : '确定退选吗？'),
    t('确认退选'), { type: 'warning' })
  const d = await api.del(`/api/activities/enrollments/${row.id}`)
  ElMessage[d.effect === 'locked' ? 'warning' : 'success'](t(d.message))
  load()
}
</script>

<style scoped>
.mob-list { display: flex; flex-direction: column; gap: 12px; }
.mob-card { background:#fff; border:1px solid #eceef1; border-radius:4px; padding:12px 14px; }
.mob-head { display:flex; justify-content:space-between; gap:8px; align-items:flex-start;
            margin-bottom:4px; }
.mob-head b { font-size:14.5px; line-height:1.45; }
.mob-line { margin-top:8px; font-size:13px; display:flex; align-items:center;
            gap:4px; flex-wrap:wrap; }
.mob-actions { margin-top:12px; padding-top:10px; border-top:1px dashed #eceef1;
               display:flex; gap:8px; flex-wrap:wrap; }
.title { color: var(--el-color-primary); cursor: pointer; }
.mob-card.row-hot { border: 1.5px solid var(--el-color-primary); background: #fffafa; }
.mob-card.row-hot.out { border-color: var(--el-color-warning); background: #fffcf6; }
.hot-label { font-size: 12px; font-weight: 600; color: var(--el-color-primary); margin-bottom: 4px; }
.row-hot.out .hot-label { color: var(--el-color-warning-dark-2); }
.hot-btn { width: 100%; margin-top: 12px; font-weight: 600; }
.wait-line { margin-top: 8px; font-size: 13px; color: var(--el-color-success); }
.checkout-time {
  font-size: 11px;
  line-height: 1.4;
  margin-top: 4px;
}
</style>
