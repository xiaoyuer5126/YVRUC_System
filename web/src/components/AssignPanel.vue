<!-- 一键分配与导入排班：只给「截止后统一分配」的那一批用，只排「待分配」里的人。
     两条路出来的是同一种方案，在这里过目、可改，确认后走同一个提交接口。 -->
<template>
  <div v-loading="loading || solving">
    <input ref="fileInput" type="file" accept=".xlsx" hidden @change="onImportFile" />

    <!-- 一键分配、导入这些动作放在父级名单那一行；这里只留试算选项 -->
    <div class="toolbar">
      <el-checkbox v-model="continuity" size="small">尽量同一人同一岗位</el-checkbox>
      <el-tooltip placement="top"
                  content="本活动别处排过同名岗位的人，优先留在这个岗位">
        <el-icon class="dim"><QuestionFilled /></el-icon>
      </el-tooltip>
      <span style="margin-left:auto" class="dim" v-if="preview">
        已报名 {{ preview.total_enrolled }} 人 · 建议 {{ preview.total_assigned }} 人上岗
      </span>
    </div>

    <div class="dim" style="margin-bottom:12px">
      只排未分配岗位的志愿者，按报名先后匹配满足条件的岗位，不满足条件的不排入；
      人不够时按各岗位的缺口比例均摊。需要组长、还没有组长的岗位，从愿任组长的人里按报名先后建议一位。
      导入排班用「导出排班表」的文件，改好「岗位」「组长」两列再传回来。
    </div>

    <template v-if="preview">
      <el-alert v-if="preview.errors?.length" type="warning" :closable="false"
                :title="`排班表里有 ${preview.errors.length} 行没有导入`">
        <div v-for="e in preview.errors" :key="e.row">第 {{ e.row }} 行：{{ e.message }}</div>
      </el-alert>
      <el-alert v-if="leaderNames.length" type="info" :closable="false"
                :title="`确认发布后设为组长：${leaderNames.join('、')}`">
        可在分配明细的「组长」列改选或取消；已在岗位上的人要换组长，请发布后在名单里设。
      </el-alert>
      <!-- 岗位统计 -->
      <div class="section-title">各岗位建议人数</div>
      <el-table :data="preview.position_stats" size="small" border style="margin-bottom:12px">
        <el-table-column prop="name" label="岗位" min-width="120" />
        <el-table-column prop="location" label="地点" min-width="110" />
        <el-table-column prop="requirement_desc" label="条件" min-width="120" />
        <el-table-column label="组长" width="70">
          <template #default="{row}">
            <el-tag v-if="row.needs_leader" size="small" type="warning" effect="plain">需要</el-tag>
            <span v-else class="dim">—</span>
          </template>
        </el-table-column>
        <el-table-column label="名额" width="110">
          <template #default="{row}">{{ row.quota }}</template>
        </el-table-column>
        <el-table-column label="已在岗" width="80">
          <template #default="{row}">{{ row.existing }}</template>
        </el-table-column>
        <el-table-column label="建议排入" width="90">
          <template #default="{row}"><b>{{ row.planned }}</b></template>
        </el-table-column>
        <el-table-column label="缺口" width="80">
          <template #default="{row}">
            <span :style="{color: gap(row) > 0 ? '#e6a23c' : '#67c23a'}">{{ gap(row) }}</span>
          </template>
        </el-table-column>
      </el-table>

      <div class="section-title">分配明细（可直接修改"建议岗位"列再应用）</div>
      <div class="scroll-x">
      <el-table :data="rows" size="small" border max-height="420" style="min-width:720px">
        <el-table-column label="姓名" width="110">
          <template #default="{row}">
            <b>{{ row.user.name }}</b>
            <el-tooltip v-if="row.leader_willing" content="愿意担任组长" placement="top">
              <el-tag size="small" type="warning" effect="plain"
                      style="margin-left:4px">愿任组长</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column prop="user.student_id" label="学号" width="110" />
        <el-table-column prop="user.college" label="学院" width="120" />
        <el-table-column label="报名时间" width="150">
          <template #default="{row}"><span class="dim">{{ fmtDTShort(row.joined_at) }}</span></template>
        </el-table-column>
        <el-table-column label="原岗位" width="100">
          <template #default="{row}">{{ stationName(row.current_position_id) || '未分配' }}</template>
        </el-table-column>
        <el-table-column label="本人意愿" width="100">
          <template #default="{row}">
            <el-tooltip placement="top"
                        :content="row.allow_reassign ? '本人接受岗位调剂'
                                                     : '本人不接受调剂，调整将计入留痕'">
              <el-tag size="small" effect="plain"
                      :type="row.allow_reassign ? 'success' : 'info'">
                {{ row.allow_reassign ? '接受调剂' : '不接受调剂' }}
              </el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="建议岗位" min-width="200">
          <template #default="{row}">
            <el-select v-model="row.target" size="small" clearable placeholder="留在待分配">
              <el-option v-for="s in targetOpts" :key="s.value" :value="s.value"
                         :label="`${s.label}（余${s.left}）`" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="组长" width="60" align="center">
          <template #default="{row}">
            <el-checkbox v-model="row.leader" :disabled="!canLead(row)"
                         @change="v => v && onlyLeader(row)" />
          </template>
        </el-table-column>
        <el-table-column label="变化" width="90">
          <template #default="{row}">
            <el-tag v-if="!row.target" size="small" type="info" effect="plain">待分配</el-tag>
            <el-tag v-else-if="row.target === row.current_position_id" size="small" type="success" effect="plain">保持</el-tag>
            <el-tag v-else-if="row.continuity" size="small" type="success" effect="plain">同岗延续</el-tag>
            <el-tag v-else-if="isWaiting(row)" size="small" type="primary" effect="plain">新排入</el-tag>
            <el-tag v-else size="small" :type="row.allow_reassign ? 'warning' : 'danger'"
                    effect="plain">
              {{ row.allow_reassign ? '调整' : '调整(违意愿)' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="超额强制" width="90">
          <template #default="{row}">
            <el-tooltip content="名额已满仍要排入时勾选，计入留痕" placement="top">
              <el-checkbox v-model="row.force" :disabled="!overQuota(row)" />
            </el-tooltip>
          </template>
        </el-table-column>
      </el-table>
      </div>

      <div v-if="preview.unassigned.length" class="section-title">
        暂未能分配（{{ preview.unassigned.length }} 人）
      </div>
      <el-tag v-for="u in preview.unassigned" :key="u.user.id" type="danger" effect="plain"
              style="margin-right:8px;margin-bottom:4px">
        {{ u.user.name }}（{{ u.user.student_id }}）· {{ u.reason }}
      </el-tag>

      <el-alert v-if="unwillingMoved" type="warning" :closable="false"
                :title="`有 ${unwillingMoved} 人报名时选择了不接受调剂，本方案仍会调换其岗位`" />

      <div style="margin-top:12px;text-align:right">
        <div class="btn-row">
          <el-button @click="resetEdit">还原为系统建议</el-button>
          <el-button type="primary" :loading="applying" @click="apply">确认并发布分配</el-button>
        </div>
        <div class="dim" style="margin-top:8px">发布后将向每人发送岗位通知</div>
      </div>
    </template>

    <el-empty v-else description="点击名单上方的「一键分配岗位」开始试算，或「导入排班」" />
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, fmtDTShort, uploadFile } from '../api'

const props = defineProps({
  shift: { type: Object, required: true },
})
const emit = defineEmits(['reload'])

const loading = ref(false)
const solving = ref(false)
const applying = ref(false)
const continuity = ref(true)
const preview = ref(null)
const rows = ref([])

// 父级的名单那一行触发试算与导入
defineExpose({ runPreview, openImport, importFile, solving })

const stationOpts = computed(() =>    // vuecheck: script-only，模板经 targetOpts 读它
  props.shift.positions.map(s => ({
    value: s.id, label: s.name,
    left: Math.max(0, s.quota - (s.enrolled || 0)),
  })))
const holderId = computed(  // vuecheck: script-only，模板经 isWaiting、targetOpts 读它
  () => props.shift.positions.find(s => s.is_placeholder)?.id)
// 方案里能选的去处：真实岗位。清空就是留在 / 放回「待分配」
const targetOpts = computed(() => stationOpts.value.filter(s => s.value !== holderId.value))
const isWaiting = row => !row.current_position_id || row.current_position_id === holderId.value

function stationName(sid) {
  const s = props.shift.positions.find(x => x.id === sid)
  return s ? s.name : ''
}

// 本人不接受调剂、方案又把他挪出原岗位的人数（只提示，不拦）
const unwillingMoved = computed(() => rows.value.filter(
  r => !r.allow_reassign && !isWaiting(r)
       && (r.target || holderId.value) !== r.current_position_id).length)

// 编辑态行
function buildRows() {
  rows.value = preview.value.plan.map(r => ({
    ...r, target: r.position_id || '', force: false, over: false, leader: !!r.leader,
  }))
}

// —— 组长：一个组只设一位。同组岗位要组长时，这个岗位上的人才能勾 ——
const statOf = pid => preview.value?.position_stats.find(s => s.position_id === pid)
const canLead = row => !!(row.target && statOf(row.target)?.group_needs_leader)
function onlyLeader(row) {
  const key = statOf(row.target)?.group_key
  for (const r of rows.value) {
    if (r !== row && r.leader && statOf(r.target)?.group_key === key) r.leader = false
  }
  // 不在明细里的人（已在岗位上）被建议为同组组长的，也让位
  extraLeaders.value = extraLeaders.value.filter(
    x => statOf(x.position_id)?.group_key !== key)
}
// 建议或导入的组长里不在明细中的人：岗位不变，只设组长
const extraLeaders = ref([])   // vuecheck: script-only，模板经 leaderNames 读它
const leaderRows = computed(  // vuecheck: script-only，模板经 leaderNames 读它
  () => rows.value.filter(r => r.leader && canLead(r)))
const leaderNames = computed(() => [
  ...leaderRows.value.map(r => `${r.user.name}（${statOf(r.target)?.name}）`),
  ...extraLeaders.value.map(x => `${x.name}（${statOf(x.position_id)?.name || x.scope}）`),
])
function resetEdit() { buildRows(); setExtraLeaders() }
function overQuota(row) {
  const s = props.shift.positions.find(x => x.id === row.target)
  return s ? s.remaining <= 0 : false
}

const gap = row => row.quota - row.existing - row.planned

/** 点了之前先看要不要：普通岗位人人自己选好了；这一批统一分配里没人在
 *  待分配，也就没什么可排的。后端同样拦，这里先给一句好懂的话。 */
function notNeeded(forImport) {
  if (!props.shift.needs_assign) {
    ElMessage.info('该活动为即选岗位，志愿者报名时已选定岗位，无需排班；'
                   + '如需个别调整，请使用名单中的「调岗」')
    return true
  }
  if (!props.shift.positions.some(s => !s.is_placeholder)) {
    ElMessage.warning('请先在「岗位设置」中为该批次创建岗位')
    return true
  }
  if (!forImport && !props.shift.unassigned_count) {
    ElMessage.info('该批次没有待分配人员，无需一键分配；如需整体调整，可使用「导入排班」')
    return true
  }
  return false
}

async function runPreview() {
  if (notNeeded(false)) return
  solving.value = true
  try {
    preview.value = await api.post(
      `/api/staff/shifts/${props.shift.id}/assign/preview`,
      { continuity: continuity.value })
    buildRows()
    setExtraLeaders()
  } finally { solving.value = false }
}

// —— 导入排班 ——
const fileInput = ref(null)
function setExtraLeaders() {
  const inRows = new Set(rows.value.map(r => r.enrollment_id))
  extraLeaders.value = (preview.value.leader_picks || [])
    .filter(x => !inRows.has(x.enrollment_id))
}
function openImport() {
  if (notNeeded(true)) return
  fileInput.value.value = ''
  fileInput.value.click()
}
function onImportFile(e) {
  const file = e.target.files?.[0]
  if (file) doImport(file)
}
/** 拖到「导入排班」按钮上的表格：和点按钮选文件一样先查这一批要不要排班。 */
function importFile(file) {
  if (notNeeded(true)) return
  doImport(file)
}
async function doImport(file) {
  solving.value = true
  try {
    const d = await uploadFile(`/api/staff/shifts/${props.shift.id}/assign/import`, file)
    if (!d.plan.length && !d.errors.length) {
      ElMessage.info('排班表中的岗位与当前一致，没有需要调整的人员')
      return
    }
    preview.value = d
    buildRows()
    setExtraLeaders()
  } finally { solving.value = false }
}

async function apply() {
  const fullPlan = rows.value.map(r => ({
    enrollment_id: r.enrollment_id, position_id: r.target, force: r.force }))
  applying.value = true
  try {
    const d = await api.post(`/api/staff/shifts/${props.shift.id}/assign/apply`,
      { plan: fullPlan, source: 'assign' })
    // 组长要等人落到岗位上才能设，所以放在发布之后逐个设
    const leaderIds = [...leaderRows.value.map(r => r.enrollment_id),
                       ...extraLeaders.value.map(x => x.enrollment_id)]
    for (const id of leaderIds) {
      await api.post(`/api/staff/enrollments/${id}/leader`, { is_leader: true })
    }
    ElMessage.success(d.summary + (d.applied ? '，通知已发送' : '')
                      + (leaderIds.length ? `；已设 ${leaderIds.length} 位组长` : ''))
    preview.value = null
    extraLeaders.value = []
    emit('reload')
  } catch (e) {
    ElMessage.error(e.message + '，可勾选「强制」后重试')
  } finally { applying.value = false }
}
</script>

<style scoped>
.scroll-hint { margin: -8px 0 8px; }
@media (min-width: 861px) { .scroll-hint { display: none; } }
</style>
