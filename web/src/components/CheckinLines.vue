<!-- 「我的报名」的签到情况：不用标签，一行签到、一行签退（2026-12-18 负责人定）。
       未签到
       签到 15:52 / 未签退         还能自己签退；时段结束后仍没签退的「未签退」标橙
       签到 15:52 / 签退 16:45     自己签退或负责人补签退
       签到 15:52 / 自动签退 17:00 码关了或过了截止，按时段结束兜底（后端 checkout_state=auto，
                                   和算时长同一条规则现算）
     「到场即按时段计时」的岗位不用签退，没签退时第二行写「按时段计时」；只记出勤的不写第二行。
     时间灵活的岗位一张码签一轮：显示这一轮，签过不止一轮的加一行「共签到 N 次」。 -->
<template>
  <div class="ck-lines">
    <div v-if="row.excused && !row.checked_in">{{ t('已请假') }}</div>
    <div v-else-if="!row.checked_in">{{ t('未签到') }}</div>
    <template v-else>
      <div>{{ t('签到 {0}', [hhmm(row.checkin_at)]) }}</div>
      <div v-if="second" :class="{ warn: overdue }">{{ second }}</div>
    </template>
    <div v-if="row.shift?.flexible_time && row.checkin_count > 1">{{ t('共签到 {0} 次', [row.checkin_count]) }}</div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { t } from '../i18n'
import { hhmm } from '../composables/signNow'

const props = defineProps({ row: { type: Object, required: true } })

const mode = computed(() => props.row.shift?.hours_mode)

const second = computed(() => {
  const r = props.row
  if (r.checkout_state === 'done') return t('签退 {0}', [hhmm(r.checkout_at)])
  if (r.checkout_state === 'auto' && mode.value === 'checkin') {
    return t('自动签退 {0}', [hhmm(r.auto_checkout_at)])
  }
  if (mode.value === 'fixed') return t('按时段计时')
  if (mode.value === 'none') return ''
  return t('未签退')
})

// 时段已经结束、还能自己签退却没签：标橙提醒他去签
const overdue = computed(() => {
  if (props.row.checkout_state !== 'open' || mode.value !== 'checkin') return false
  const end = props.row.shift?.period_end || props.row.shift?.end_time
  return !!end && new Date(end.replace(' ', 'T')) < new Date()
})
</script>

<style scoped>
.ck-lines { font-size: 13px; line-height: 1.6; color: var(--el-text-color-secondary); }
.warn { color: var(--el-color-warning); }
</style>
