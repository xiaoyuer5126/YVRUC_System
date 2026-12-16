<!-- 让 AI 改岗位：岗位设置页的悬浮按钮。改的范围是表里勾选的岗位，一个都没勾就是全部岗位。
     用一句话说要怎么改，或者贴一份更新后的通知；AI 只出「原值 → 新值」，每个岗位可以
     不一样（比如按各自的时段改名）。管理者逐条勾选，点保存才走批量修改接口——一个事务，
     有一处被拦下就一处都不改。 -->
<template>
  <AiAssist ref="assist" title="让 AI 改岗位" :fab-tip="scopeText" :run="run"
            placeholder="说一句要怎么改，如：通州校区的岗位都限男生；岗位名后面加上时段。也可以贴一份更新后的通知，让 AI 对照着改。"
            :hint="`${scopeText}。AI 只列出「原值 → 新值」，逐条勾选后才保存；名额、时段不改，也不新建岗位（新建请点下方「新建」里的「智能起草」）。`">
    <template #preview>
      <el-empty v-if="!items.length" description="没有要改的地方" />
      <div v-for="c in items" :key="c.id" class="ai-group">
        <div class="ai-head">
          <b>{{ c.name }}</b>
          <span class="dim">{{ c.time_text }}</span>
          <el-tag v-if="c.batch" size="small" effect="plain" type="warning">{{ c.batch }}</el-tag>
        </div>
        <div v-for="k in Object.keys(c.fields)" :key="k" class="ai-row">
          <el-checkbox v-model="c.pick[k]">{{ LABELS[k] || k }}</el-checkbox>
          <div class="ai-diff">
            <span class="old">{{ show(k, c.before[k]) }}</span>
            <span class="dim">→</span>
            <span class="new">{{ show(k, c.fields[k]) }}</span>
          </div>
        </div>
      </div>
    </template>
    <template #footer="{ close }">
      <el-button @click="close">先不用</el-button>
      <el-button type="primary" :disabled="!pickedCount" :loading="saving" @click="save(close)">
        保存勾选的 {{ pickedCount }} 处
      </el-button>
    </template>
  </AiAssist>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { aiForm } from '../ai'
import AiAssist from './AiAssist.vue'

const props = defineProps({
  activityId: { type: String, required: true },
  // 表里勾选的岗位行（{ p }），空 = 全部岗位
  rows: { type: Array, default: () => [] },
  total: { type: Number, default: 0 },
})
const emit = defineEmits(['saved'])

const assist = ref(null)
// 页面上「让 AI 改」按钮靠它打开抽屉；不暴露的话按钮点了只会报 show is not a function
defineExpose({ show: () => assist.value?.show() })
const items = ref([])          // 对比，每条带 pick：字段 → 勾没勾
const saving = ref(false)

const scopeText = computed(() => (props.rows.length
  ? `让 AI 改选中的 ${props.rows.length} 个岗位` : `让 AI 改全部 ${props.total} 个岗位`))

const LABELS = {
  name: '岗位名称', location: '服务地点', waitlist_quota: '候补名额',
  requirement_tags: '条件要求', service_task: '服务任务', position_requirement: '岗位要求',
  training_note: '培训内容', needs_leader: '需要组长', leader_task: '组长任务',
  group_name: '岗位组', attire: '志愿服装', attire_note: '服装备注',
  pay_optional: '可选劳务', pay_note: '劳务备注', note: '备注',
  hours_mode: '时长认定', lock_hours: '开场前确认名单',
}
const ATTIRE = { none: '无要求', issued: '统一发放', own: '志愿者自备' }
const HOURS = { fixed: '固定计时', checkin: '扫码计时', none: '不计时长' }

function show(key, v) {
  if (key === 'requirement_tags') {
    const parts = Object.entries(v || {})
      .map(([k, x]) => `${k}：${(Array.isArray(x) ? x : [x]).join('、')}`)
    return parts.length ? parts.join('；') : '不限'
  }
  if (typeof v === 'boolean') return v ? '是' : '否'
  if (key === 'attire') return ATTIRE[v] || v
  if (key === 'hours_mode') return HOURS[v] || v
  if (key === 'lock_hours') return v ? `${v} 小时` : '不自动确认'
  return v === '' || v === null || v === undefined ? '（空）' : String(v)
}

const pickedCount = computed(() => items.value
  .reduce((n, c) => n + Object.values(c.pick).filter(Boolean).length, 0))

async function run(text, files) {
  const form = aiForm(text, files)
  form.append('ids', props.rows.map(r => r.p.id).join(','))
  const d = await api.post(`/api/staff/ai/activities/${props.activityId}/posts-revise`, form)
  items.value = JSON.parse(JSON.stringify(d.changes)).map(c => ({
    ...c, pick: Object.fromEntries(Object.keys(c.fields).map(k => [k, true])),
  }))
  return d
}

async function save(close) {
  const list = items.value
    .map(c => ({ id: c.id, fields: Object.fromEntries(
      Object.entries(c.fields).filter(([k]) => c.pick[k])) }))
    .filter(x => Object.keys(x.fields).length)
  saving.value = true
  try {
    const d = await api.post(`/api/staff/activities/${props.activityId}/positions/batch`,
                             { items: list })
    ElMessage.success(`已修改 ${d.updated} 个岗位`)
    for (const w of d.warnings || []) ElMessage.warning(w)
    close()
    assist.value.reset()
    items.value = []
    emit('saved')
  } catch { /* 后端的提示 api 层已经弹过；一处都没改 */ } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.ai-group { border: 1px solid #eceef1; border-radius: 4px; padding: 12px;
            margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }
.ai-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ai-row { display: flex; gap: 12px; align-items: flex-start; }
.ai-row .el-checkbox { width: 96px; flex-shrink: 0; }
.ai-diff { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; gap: 4px 8px;
           white-space: pre-wrap; word-break: break-word; }
.ai-diff .old { color: #909399; text-decoration: line-through; }
.ai-diff .new { color: var(--el-color-success); }
</style>
