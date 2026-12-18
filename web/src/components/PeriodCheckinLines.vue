<!-- 有几个时段的岗位：「我的报名」里签到情况逐段一行，例如
       08:00–12:00　签到 08:02　签退 12:01
       13:00–17:00　未签到
     每段的写法和 CheckinLines 一样（自动签退、按时段计时、未签退标橙）。 -->
<template>
  <div class="pd-lines">
    <div v-for="p in periods" :key="p.id" class="pd-line">
      <span class="when">{{ tTime(p.text) }}</span>
      <span v-if="!p.checked_in">{{ t('未签到') }}</span>
      <template v-else>
        <span>{{ t('签到 {0}', [hhmm(p.checkin_at)]) }}</span>
        <span v-if="p.checkout_state === 'done'">{{ t('签退 {0}', [hhmm(p.checkout_at)]) }}</span>
        <span v-else-if="mode === 'fixed'">{{ t('按时段计时') }}</span>
        <template v-else-if="mode === 'none'" />
        <span v-else-if="p.checkout_state === 'auto'">{{ t('自动签退 {0}', [hhmm(p.auto_checkout_at)]) }}</span>
        <span v-else :class="{ warn: ended(p) }">{{ t('未签退') }}</span>
      </template>
    </div>
  </div>
</template>

<script setup>
import { t, tTime } from '../i18n'
import { hhmm } from '../composables/signNow'

defineProps({ periods: { type: Array, required: true },
              mode: { type: String, default: 'checkin' } })   // 岗位的时长认定方式 hours_mode

const ended = p => !!p.end_time && new Date(p.end_time.replace(' ', 'T')) < new Date()
</script>

<style scoped>
.pd-lines { font-size: 13px; line-height: 1.6; color: var(--el-text-color-secondary); }
.pd-line { display: flex; flex-wrap: wrap; column-gap: 12px; }
.when { color: var(--el-text-color-regular); }
.warn { color: var(--el-color-warning); }
</style>
