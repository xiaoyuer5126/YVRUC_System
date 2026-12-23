<template>
  <el-card shadow="never" class="ov-card">
    <div class="ov-head">
      <b>活动概览</b>
      <RefreshBar size="small" :load="load" :at="at" />
    </div>
    <div v-if="!d" class="dim">{{ failed ? '概览加载失败，点「刷新」重试' : '正在加载…' }}</div>
    <template v-else>
      <div class="ov-kpis">
        <div v-for="k in kpis" :key="k.label" class="ov-kpi"
             :class="[k.tone, { link: k.open }]" @click="k.open?.()">
          <div class="ov-v">{{ k.value }}</div>
          <div class="dim">{{ k.label }}<template v-if="k.open"> ›</template></div>
          <div v-if="k.sub" class="ov-sub dim">{{ k.sub }}</div>
        </div>
      </div>

      <!-- 各岗位报满情况：只列服务岗位，培训/彩排不招人。同名岗位的几个时段合一张
           卡，卡里一个时段一行；统一分配一张卡，列它的岗位。宽屏一排三四张，手机上一列 -->
      <div v-if="!d.record && cards.length" class="ov-shifts">
        <div class="ov-title">各岗位报满情况（{{ fullSlots }}/{{ slotCount }} 个时段已满）</div>
        <div class="ov-grid">
          <div v-for="c in cards" :key="c.key" class="ov-shift">
            <div class="ov-row">
              <span class="ov-name">
                <b>{{ c.kind === 'assign' ? '报名后统一分配：' : '' }}{{ c.group ? c.group + ' · ' : '' }}{{ c.name }}</b>
                <span class="dim">{{ c.slots.length > 1 ? ` 共 ${c.slots.length} 个时段` : ' ' + c.slots[0].time }}</span>
              </span>
              <span class="ov-tags">
                <el-tag v-if="c.full" size="small" type="success">已满</el-tag>
                <template v-if="c.slots.length === 1">
                  <el-tag v-if="c.slots[0].paused" size="small" type="warning">暂停报名</el-tag>
                  <el-tag v-if="c.slots[0].locked" size="small" type="info">名单已确认</el-tag>
                </template>
                <el-tag v-if="c.total.waitlist" size="small" type="info">候补 {{ c.total.waitlist }}</el-tag>
                <el-tag v-if="c.unassigned" size="small" type="info" effect="plain">
                  待分配 {{ c.unassigned }}
                </el-tag>
              </span>
            </div>
            <div class="ov-bar">
              <el-progress :percentage="pct(c.total.occupied, c.total.capacity)" :stroke-width="8"
                           :status="c.full ? 'success' : ''" :show-text="false" />
              <span class="ov-num">{{ c.total.occupied }}/{{ c.total.capacity }}</span>
            </div>
            <div v-if="stats(c.total).length" class="ov-stats dim">
              <span v-for="t in stats(c.total)" :key="t.k" :class="{ warn: t.warn }">{{ t.k }} {{ t.v }}</span>
            </div>
            <!-- 几个时段：一个时段一行 -->
            <template v-if="c.slots.length > 1">
              <div v-for="g in c.slots" :key="g.shift_id" class="ov-pos">
                <span class="ov-pname">
                  <!-- 几个时段分属不同岗位组时，卡头不写组名，组名写在各自这一行 -->
                  <b v-if="!c.group && g.group">{{ g.group }}</b>
                  {{ g.time }}
                  <el-tag v-if="g.full" size="small" type="success" effect="plain">满</el-tag>
                  <el-tag v-if="g.paused" size="small" type="warning" effect="plain">暂停</el-tag>
                  <el-tag v-if="g.locked" size="small" type="info" effect="plain">已确认</el-tag>
                  <span v-if="g.waitlist" class="dim">候补 {{ g.waitlist }}</span>
                </span>
                <div class="ov-bar">
                  <el-progress :percentage="pct(g.occupied, g.capacity)" :stroke-width="6"
                               :status="g.full ? 'success' : ''" :show-text="false" />
                  <span class="ov-num">{{ g.occupied }}/{{ g.capacity }}</span>
                </div>
                <div v-if="stats(g).length" class="ov-stats dim">
                  <span v-for="t in stats(g)" :key="t.k" :class="{ warn: t.warn }">{{ t.k }} {{ t.v }}</span>
                </div>
              </div>
            </template>
            <!-- 统一分配：列它的岗位，数的是已分到该岗位的人 -->
            <div v-for="p in c.positions" :key="p.id" class="ov-pos">
              <span class="ov-pname">
                {{ p.group ? p.group + ' · ' : '' }}{{ p.name }}
                <el-tag v-if="p.paused" size="small" type="warning" effect="plain">暂停</el-tag>
                <el-tag v-if="p.locked" size="small" type="info" effect="plain">已确认</el-tag>
                <span v-if="p.waitlist" class="dim">候补 {{ p.waitlist }}</span>
              </span>
              <div class="ov-bar">
                <el-progress :percentage="pct(p.occupied, p.quota)" :stroke-width="6"
                             :status="p.full ? 'success' : ''" :show-text="false" />
                <span class="ov-num">{{ p.occupied }}/{{ p.quota }}</span>
              </div>
            </div>
          </div>
        </div>
        <div class="dim ov-note">
          名额占用含转正待确认的名额；报名后统一分配按整场名额算，岗位一行是已分到该岗位的人数。
          签到只算已开始的时段。时长和违规见上方合计，不按时段拆。
        </div>
      </div>
    </template>
    <ViolationListDialog ref="vioDlg" :activity-id="activityId" @changed="load" />
  </el-card>
</template>

<script setup>
/**
 * 活动管理页「概览」页签：报名、签到、时长、违规几个数，加各岗位报满情况
 * （同名岗位的几个时段合一张卡，统一分配一张卡）。
 * 口径写在后端接口上（staff_ops.activity_overview）。不自动轮询，跟页上其他
 * 现场数据一样点「刷新」才拉；每次切回这个页签时父组件也会调一次 load。
 */
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { loadRules, rules } from '../composables/platformRules'
import RefreshBar from './RefreshBar.vue'
import ViolationListDialog from './ViolationListDialog.vue'

const props = defineProps({ activityId: { type: String, required: true } })

const d = ref(null)
const at = ref(0)
const vioDlg = ref(null)
const failed = ref(false)

async function load() {
  try {
    d.value = await api.get(`/api/staff/activities/${props.activityId}/overview`,
                            { silent: true })
    at.value = Date.now()
    failed.value = false
  } catch {
    failed.value = true
  }
}
onMounted(() => { loadRules(); load() })
defineExpose({ load })

const pct = (n, cap) => (cap ? Math.min(100, Math.round((n / cap) * 100)) : 0)
const fmtH = h => `${+Number(h).toFixed(2)}`
const cards = computed(() => d.value?.cards || [])
const slotCount = computed(() => cards.value.reduce((n, c) => n + c.slots.length, 0))
const fullSlots = computed(() => cards.value.reduce((n, c) => n + c.total.full_slots, 0))
// 一行（或卡头）上的签到几项：没有的不列，免得满屏的 0
const stats = x => [
  x.due ? { k: '签到', v: `${x.arrived}/${x.due}` } : null,
  x.not_checked_out ? { k: '未签退', v: x.not_checked_out, warn: true } : null,
  x.locked_quit ? { k: '确认后退出', v: x.locked_quit, warn: true } : null,
].filter(Boolean)

const kpis = computed(() => {
  const x = d.value
  if (!x) return []
  const h = x.hours
  const hours = {
    label: h.approved ? '已核准志愿时长(h)' : '已确认志愿时长(h)·未核准',
    value: fmtH(h.total),
    sub: h.party_school ? `含党校同学 ${fmtH(h.party_school)}` : '',
  }
  // 劳务另起一张，不与志愿时长相加：志愿时长报志愿北京，劳务发报酬。没有劳务不显示
  // 同一批时长记录、同一个核准状态，标题跟着志愿时长那格一起标
  const pay = h.pay ? { label: h.approved ? '已核准劳务时长(h)' : '已确认劳务时长(h)·未核准',
                        value: fmtH(h.pay) } : null
  // 有违规才能点开：列出本活动全部违规，登记错了在那里撤
  const vio = { label: '违规记录', value: x.violations, tone: x.violations ? 'warn' : '',
                open: x.violations ? () => vioDlg.value?.open() : null }
  if (x.record) return [{ label: '名单人数', value: x.roster }, hours, pay, vio].filter(Boolean)
  const e = x.enroll, c = x.checkin
  // 开抢前最关心有多少人在等，排第一；开始报名后挪到末尾留作参考
  const subs = { label: '订阅报名提醒', value: x.subscribers,
                 sub: x.reg_started ? '报名已开始' : `开始前 ${rules.reg_reminder_minutes} 分钟提醒` }
  return [
    ...(x.reg_started ? [] : [subs]),
    { label: '报名人次 / 总名额', value: `${e.count} / ${e.capacity}`,
      sub: `去重 ${e.people} 人` + (e.applied ? ` · 待筛选 ${e.applied}` : '') },
    { label: '候补', value: e.waitlist },
    { label: '签到率', value: c.rate === null ? '—' : `${Math.round(c.rate * 1000) / 10}%`,
      sub: c.due ? `${c.arrived}/${c.due}（已开始的岗位）` : '暂无已开始的岗位' },
    { label: '未签退', value: c.not_checked_out, tone: c.not_checked_out ? 'warn' : '' },
    hours,
    ...(pay ? [pay] : []),
    vio,
    { label: '确认后退出', value: x.locked_quit, tone: x.locked_quit ? 'warn' : '' },
    ...(x.reg_started ? [subs] : []),
  ]
})
</script>

<style scoped>
.ov-card { border-radius: 4px; }
.ov-head { display: flex; align-items: center; justify-content: space-between;
           gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.ov-kpis { display: grid; grid-template-columns: repeat(auto-fill, minmax(132px, 1fr)); gap: 8px; }
.ov-kpi { background: #f7f8fa; border-radius: 4px; padding: 8px 12px; min-width: 0; }
.ov-kpi.warn .ov-v { color: var(--el-color-danger); }
.ov-kpi.link { cursor: pointer; }
.ov-kpi.link:hover { background: #eef1f6; }
.ov-v { font-size: 20px; font-weight: 700; line-height: 1.4; }
.ov-sub { font-size: 12px; }
.ov-shifts { margin-top: 16px; }
.ov-title { font-weight: 600; margin-bottom: 8px; }
.ov-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); gap: 12px; }
.ov-shift { border: 1px solid #eceef1; border-radius: 4px; padding: 8px 12px; min-width: 0; }
.ov-row { display: flex; align-items: center; justify-content: space-between;
          gap: 8px; flex-wrap: wrap; }
.ov-name { min-width: 0; }
.ov-tags { display: inline-flex; gap: 4px; flex-wrap: wrap; }
.ov-bar { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
.ov-bar .el-progress { flex: 1; min-width: 0; }
.ov-num { font-variant-numeric: tabular-nums; font-size: 12px; min-width: 48px; text-align: right; }
.ov-pos { padding-left: 12px; margin-top: 4px; font-size: 13px; }
.ov-pname { display: inline-flex; align-items: center; gap: 4px; flex-wrap: wrap; }
.ov-note { font-size: 12px; margin-top: 8px; }
.ov-stats { display: flex; gap: 12px; flex-wrap: wrap; font-size: 12px; margin-top: 4px; }
.ov-stats .warn { color: var(--el-color-danger); }
</style>
