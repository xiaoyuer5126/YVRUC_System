<!-- 批量修改岗位：岗位设置表里勾了几行，一次改它们的公共字段。
     每一项前有「修改此项」的勾，不勾的一律不动；选中的岗位原值不一样时显示「多个值」。
     名额、时段各岗位各不一样，不在这里改；学习材料是上传类的，也逐个改。
     统一分配里分好的岗位，备注、计时、自动锁定挂在它那一批上，改了作用到整批。
     保存走批量接口，一个事务：有一个岗位被拦下就一个都不改，不会停在改了一半。 -->
<template>
  <el-dialog :model-value="modelValue" :title="`批量修改 ${rows.length} 个岗位`" width="680"
             @update:model-value="v => emit('update:modelValue', v)" @open="reset">
    <div class="dim" style="margin-bottom:12px">
      勾选「修改此项」的才会改，其余保持原样。名额、时段与学习材料请逐个岗位修改。
    </div>
    <el-form label-width="120px">
      <div v-for="f in FIELDS" :key="f.key" class="batch-item"
           :class="{ on: on[f.key] }">
        <el-checkbox v-model="on[f.key]" class="batch-pick">{{ f.label }}</el-checkbox>
        <div class="batch-input">
          <template v-if="f.key === 'name'">
            <el-input v-model="form.name" maxlength="128" :disabled="!on.name"
                      :placeholder="hint('name')" />
            <div class="dim">同一批报名后统一分配里岗位名不能重复，改成重名会被拦下</div>
          </template>
          <el-input v-else-if="f.key === 'location'" v-model="form.location" maxlength="128"
                    :disabled="!on.location" :placeholder="hint('location', '留空则用活动地点')" />
          <template v-else-if="f.key === 'waitlist_quota'">
            <el-input-number v-model="form.waitlist_quota" :min="0" :disabled="!on.waitlist_quota" />
            <span v-if="mixed('waitlist_quota')" class="dim" style="margin-left:8px">原来是多个值</span>
          </template>
          <el-select v-else-if="f.key === 'tag_gender'" v-model="form.tag_gender" clearable
                     :disabled="!on.tag_gender" :placeholder="tagHint('性别', '性别（不限）')">
            <el-option value="女" label="限女生" /><el-option value="男" label="限男生" />
          </el-select>
          <el-select v-else-if="f.key === 'tag_campus'" v-model="form.tag_campus" multiple clearable
                     collapse-tags :disabled="!on.tag_campus"
                     :placeholder="tagHint('校区', '校区（不限）')">
            <el-option v-for="c in campuses" :key="c" :value="c" :label="c" />
          </el-select>
          <el-select v-else-if="f.key === 'tag_stage'" v-model="form.tag_stage" multiple clearable
                     collapse-tags :disabled="!on.tag_stage"
                     :placeholder="tagHint('学段', '学段（不限）')">
            <el-option v-for="s in stages" :key="s" :value="s" :label="s" />
          </el-select>
          <el-select v-else-if="f.key === 'tag_college'" v-model="form.tag_college" multiple
                     clearable collapse-tags filterable :disabled="!on.tag_college"
                     :placeholder="tagHint('学院', '学院（不限）')">
            <el-option v-for="c in colleges" :key="c" :value="c" :label="c" />
          </el-select>
          <el-input v-else-if="TEXTAREAS.includes(f.key)" v-model="form[f.key]" type="textarea"
                    :rows="2" :disabled="!on[f.key]" :placeholder="hint(f.key, f.empty)" />
          <template v-else-if="f.key === 'leader'">
            <el-checkbox v-model="form.needs_leader" :disabled="!on.leader">需要一名组长</el-checkbox>
            <span v-if="mixed('needs_leader')" class="dim" style="margin-left:8px">原来是多个值</span>
            <el-input v-if="form.needs_leader" v-model="form.leader_task" maxlength="256"
                      :disabled="!on.leader" :placeholder="hint('leader_task', '组长任务（必填）')"
                      style="margin-top:8px" />
          </template>
          <template v-else-if="f.key === 'group_name'">
            <el-input v-model="form.group_name" maxlength="64" :disabled="!on.group_name"
                      :placeholder="hint('group_name', '留空则各岗位自成一组')" />
            <div class="dim">组名相同的岗位共用一名组长</div>
          </template>
          <template v-else-if="f.key === 'attire_all'">
            <el-radio-group v-model="form.attire" :disabled="!on.attire_all">
              <el-radio value="none">无要求</el-radio>
              <el-radio value="issued">统一发放</el-radio>
              <el-radio value="own">志愿者自备</el-radio>
            </el-radio-group>
            <span v-if="mixed('attire')" class="dim">原来是多个值</span>
            <el-input v-if="form.attire !== 'none'" v-model="form.attire_note" maxlength="256"
                      :disabled="!on.attire_all"
                      :placeholder="hint('attire_note', '服装备注（必填）')" style="margin-top:8px" />
          </template>
          <template v-else-if="f.key === 'pay'">
            <el-checkbox v-model="form.pay_optional" :disabled="!on.pay">可选劳务</el-checkbox>
            <span v-if="mixed('pay_optional')" class="dim" style="margin-left:8px">原来是多个值</span>
            <el-input v-if="form.pay_optional" v-model="form.pay_note" maxlength="256"
                      :disabled="!on.pay" :placeholder="hint('pay_note', '劳务备注（必填）')"
                      style="margin-top:8px" />
          </template>
          <template v-else-if="f.key === 'lock_hours'">
            <span class="dim" style="margin-right:8px">开场前</span>
            <el-input-number v-model="form.lock_hours" :min="0" :max="rules.lock_hours_max"
                             :disabled="!on.lock_hours" />
            <span class="dim" style="margin-left:8px">小时自动确认名单（0 = 不自动确认）</span>
            <div v-if="mixed('lock_hours')" class="dim">原来是多个值</div>
          </template>
          <template v-else-if="f.key === 'hours_mode'">
            <el-radio-group v-model="form.hours_mode" :disabled="!on.hours_mode">
              <el-radio value="checkin">扫码计时</el-radio>
              <el-radio value="fixed">固定计时</el-radio>
              <el-radio value="none">不计时长</el-radio>
            </el-radio-group>
            <span v-if="mixed('hours_mode')" class="dim">原来是多个值</span>
          </template>
          <el-input v-else-if="f.key === 'note'" v-model="form.note" maxlength="512"
                    :disabled="!on.note" :placeholder="hint('note', '志愿者在活动页看得到')" />
        </div>
      </div>
    </el-form>
    <el-alert v-if="slotCount" type="info" show-icon :closable="false"
              :title="`选中的岗位里有 ${slotCount} 个在报名后统一分配的批次里：备注、计时方式、自动确认名单是整批共用的，改了作用到它所在的那一批`" />
    <template #footer>
      <el-button @click="emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="saving" :disabled="!picked.length" @click="save">
        修改 {{ rows.length }} 个岗位{{ picked.length ? `的 ${picked.length} 项` : '' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { rules } from '../composables/platformRules'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  activityId: { type: String, required: true },
  // 岗位设置表的行：{ kind: 'post' | 'slot', p: 岗位, g: 所在的场次 }
  rows: { type: Array, default: () => [] },
  campuses: { type: Array, default: () => [] },
  stages: { type: Array, default: () => [] },
  colleges: { type: Array, default: () => [] },
})
const emit = defineEmits(['update:modelValue', 'saved'])

const FIELDS = [
  { key: 'name', label: '岗位名称' },
  { key: 'location', label: '服务地点' },
  { key: 'waitlist_quota', label: '候补名额' },
  { key: 'tag_gender', label: '性别要求' },
  { key: 'tag_campus', label: '校区要求' },
  { key: 'tag_stage', label: '学段要求' },
  { key: 'tag_college', label: '学院要求' },
  { key: 'service_task', label: '服务任务', empty: '必填' },
  { key: 'position_requirement', label: '岗位要求', empty: '选填' },
  { key: 'training_note', label: '培训内容', empty: '选填' },
  { key: 'leader', label: '组长' },
  { key: 'group_name', label: '岗位组' },
  { key: 'attire_all', label: '志愿服装' },
  { key: 'pay', label: '报酬方式' },
  { key: 'lock_hours', label: '确认名单' },
  { key: 'hours_mode', label: '时长认定' },
  { key: 'note', label: '备注' },
]
const TEXTAREAS = ['service_task', 'position_requirement', 'training_note']
const TAGS = { tag_gender: '性别', tag_campus: '校区', tag_stage: '学段', tag_college: '学院' }
// 挂在场次上的几项：普通岗位在它自己那一场，分好的岗位在它那一批
const SHIFT_KEYS = ['note', 'hours_mode', 'lock_hours']

const on = ref({})
const form = ref({})
const saving = ref(false)

/** 一个岗位某个字段的当前值；场次上的那几项从所在的场次取。 */
function valueOf(row, key) {
  if (SHIFT_KEYS.includes(key)) {
    const g = row.kind === 'post' ? (row.p.shift || {}) : row.g
    return key === 'note' ? (g.note || '') : g[key]
  }
  const v = row.p[key]
  return v === null || v === undefined ? '' : v
}
const tagOf = (row, tag) => {
  const v = row.p.requirement_tags?.[tag]
  return v === undefined ? [] : (Array.isArray(v) ? v : [v])
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
/** 选中的岗位在这一项上原值不一样 */
function mixed(key) {
  const vals = props.rows.map(r => (key in TAGS ? [...tagOf(r, TAGS[key])].sort() : valueOf(r, key)))
  return vals.some(v => !same(v, vals[0]))
}
const hint = (key, empty = '') => (mixed(key) ? '多个值' : empty)
const tagHint = (tag, empty) => (mixed(Object.keys(TAGS).find(k => TAGS[k] === tag))
  ? '多个值' : empty)
/** 原值都一样的项预填原值；不一样的留空，显示「多个值」 */
function common(key, fallback) {
  if (mixed(key) || !props.rows.length) return fallback
  return key in TAGS ? [...tagOf(props.rows[0], TAGS[key])] : valueOf(props.rows[0], key)
}

function reset() {
  on.value = Object.fromEntries(FIELDS.map(f => [f.key, false]))
  form.value = {
    name: common('name', ''), location: common('location', ''),
    waitlist_quota: common('waitlist_quota', 0),
    tag_gender: common('tag_gender', [])[0] || '',
    tag_campus: common('tag_campus', []), tag_stage: common('tag_stage', []),
    tag_college: common('tag_college', []),
    service_task: common('service_task', ''),
    position_requirement: common('position_requirement', ''),
    training_note: common('training_note', ''),
    needs_leader: !!common('needs_leader', false), leader_task: common('leader_task', ''),
    group_name: common('group_name', ''),
    attire: common('attire', 'none') || 'none', attire_note: common('attire_note', ''),
    pay_optional: !!common('pay_optional', false), pay_note: common('pay_note', ''),
    lock_hours: common('lock_hours', rules.lock_hours_default),
    hours_mode: common('hours_mode', 'checkin') || 'checkin',
    note: common('note', ''),
  }
}

const picked = computed(() => FIELDS.filter(f => on.value[f.key]))
const slotCount = computed(() => props.rows.filter(r => r.kind === 'slot').length)

/** 勾了的项拼成每个岗位各自的那一份：条件只换勾了的那几类，别的条件原样留着 */
function fieldsFor(row) {
  const f = form.value
  const out = {}
  const o = on.value
  if (o.name) out.name = f.name.trim()
  if (o.location) out.location = f.location.trim()
  if (o.waitlist_quota) out.waitlist_quota = f.waitlist_quota
  if (Object.keys(TAGS).some(k => o[k])) {
    const tags = JSON.parse(JSON.stringify(row.p.requirement_tags || {}))
    const put = (k, v) => { if (v.length) tags[TAGS[k]] = v; else delete tags[TAGS[k]] }
    if (o.tag_gender) put('tag_gender', f.tag_gender ? [f.tag_gender] : [])
    if (o.tag_campus) put('tag_campus', f.tag_campus)
    if (o.tag_stage) put('tag_stage', f.tag_stage)
    if (o.tag_college) put('tag_college', f.tag_college)
    out.requirement_tags = tags
  }
  for (const k of TEXTAREAS) if (o[k]) out[k] = f[k]
  if (o.leader) {
    out.needs_leader = f.needs_leader
    out.leader_task = f.needs_leader ? f.leader_task : ''
  }
  if (o.group_name) out.group_name = f.group_name.trim()
  if (o.attire_all) {
    out.attire = f.attire
    out.attire_note = f.attire === 'none' ? '' : f.attire_note
  }
  if (o.pay) {
    out.pay_optional = f.pay_optional
    out.pay_note = f.pay_optional ? f.pay_note : ''
  }
  if (o.lock_hours) out.lock_hours = f.lock_hours
  if (o.hours_mode) out.hours_mode = f.hours_mode
  if (o.note) out.note = f.note
  return out
}

function problem() {
  const f = form.value
  const o = on.value
  if (o.name && !f.name.trim()) return '请填写岗位名称'
  if (o.service_task && !f.service_task.trim()) return '服务任务不能为空'
  if (o.leader && f.needs_leader && !f.leader_task.trim()) return '请填写组长任务'
  if (o.attire_all && f.attire !== 'none' && !f.attire_note.trim()) return '请填写服装备注'
  if (o.pay && f.pay_optional && !f.pay_note.trim()) return '请填写劳务备注'
  return ''
}

async function save() {
  const err = problem()
  if (err) return ElMessage.warning(err)
  saving.value = true
  try {
    const d = await api.post(`/api/staff/activities/${props.activityId}/positions/batch`, {
      items: props.rows.map(r => ({ id: r.p.id, fields: fieldsFor(r) })),
    })
    // 活动结束后改的，由页面连同「去重算时长」一起提示（见 ActivityAdminView.savedToast）
    if (!d.after_finish) ElMessage.success(`已修改 ${d.updated} 个岗位`)
    for (const w of d.warnings || []) ElMessage.warning(w)
    emit('update:modelValue', false)
    emit('saved', d)
  } catch { /* 后端的提示 api 层已经弹过；一个都没改 */ } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.batch-item { display: flex; gap: 12px; align-items: flex-start; padding: 8px 0;
              border-bottom: 1px solid #f2f3f5; }
.batch-pick { width: 112px; flex-shrink: 0; }
.batch-input { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 4px; }
.batch-input > .el-radio-group, .batch-input > .el-checkbox { align-self: flex-start; }
.batch-item:not(.on) .batch-input { opacity: .6; }
</style>
