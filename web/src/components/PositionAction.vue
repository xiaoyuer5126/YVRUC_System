<!-- 一个岗位的报名动作：选中 / 候补 / 退选 / 确认转正，以及为什么点不了。
     手机的岗位卡片、桌面的岗位表、按时间看和按岗位看共用这一份：规则只写一处，
     几种视角下按钮状态一定一致。报名、退选这些动作和「我报了哪」的状态由活动
     详情页 provide('enrollCtx') 给进来；显示哪一种由 positionState 算，详情页的
     「可报名 / 仅候补 / 不可报名」筛选用的是同一个函数。 -->
<template>
  <div class="pa">
    <template v-if="state === 'mine'">
      <template v-if="mine.status === 'pending_confirm'">
        <el-countdown format="HH:mm:ss" :value="ctx.deadlineTs(g)" />
        <el-button type="primary" size="small" :disabled="ctx.paused.value"
                   @click="ctx.confirmPromo(g)">{{ t('确认') }}</el-button>
        <el-button size="small" plain :disabled="ctx.paused.value"
                   @click="ctx.cancelEnroll(g)">{{ t('放弃') }}</el-button>
      </template>
      <template v-else>
        <el-tag :type="mine.status === 'waitlisted' ? 'warning' : 'success'" size="small">
          {{ mine.status === 'waitlisted' ? t('候补第 {0} 位', [mine.waitlist_position]) : t('已报名') }}
        </el-tag>
        <el-button v-if="ctx.canCancel(g)" size="small" type="danger" plain
                   :disabled="ctx.paused.value"
                   @click="ctx.cancelEnroll(g)">
          {{ t(mine.status === 'waitlisted' ? '退出候补' : '退选') }}
        </el-button>
      </template>
    </template>
    <!-- 统一分配：报名只从「待分配」进，真实岗位由负责人分 -->
    <span v-else-if="state === 'assigned'" class="dim">{{ t('由负责人分配') }}</span>
    <span v-else-if="state === 'taken'" class="dim">{{ takenText }}</span>
    <el-button v-else-if="state === 'queued'" size="small" disabled
               :loading="ctx.queuedHere(g, s)">
      {{ ctx.queuedHere(g, s) ? t('排队中…') : t(s.remaining > 0 ? '选中' : '候补') }}
    </el-button>
    <el-button v-else-if="state === 'ineligible'" size="small" disabled>{{ t('不符合条件') }}</el-button>
    <el-button v-else-if="state === 'paused'" size="small" disabled>{{ t('报名暂停') }}</el-button>
    <!-- 和本活动已报的岗位撞上（报名时会被拦）：文字照旧、灰着点不了。
         电脑上悬停说原因；手机没有悬停，点一下弹出同一句。按钮本身禁用后收不到
         点击，所以点击落在外面这层 span 上 -->
    <el-tooltip v-else-if="state === 'clash'" :content="g.my_clash"
                placement="top" :disabled="narrow">
      <span class="pa-clash" data-test="clash" @click="narrow && ElMessage.info(g.my_clash)">
        <el-button size="small" plain disabled>{{ enrollLabel }}</el-button>
      </span>
    </el-tooltip>
    <!-- 名额和候补都满：文字照旧、灰着点不了，报了也会被拒 -->
    <el-button v-else-if="state === 'full'" size="small" plain disabled>{{ enrollLabel }}</el-button>
    <!-- 满员只能候补：橙色描边，和报上后「候补第 N 位」的标签同色，跟「选中」分得开 -->
    <el-button v-else-if="state === 'enroll' || state === 'waitlist'" size="small" plain
               :type="!s.is_placeholder && s.remaining <= 0 ? 'warning' : 'primary'"
               @click="ctx.doEnroll(g, s)">
      {{ enrollLabel }}
    </el-button>
    <el-button v-else size="small" disabled>{{ ctx.closedText(g) }}</el-button>
  </div>
  <div v-if="showWhy && s.eligible === false && !g.my_enrollment" class="pa-why">
    {{ tTags(s.ineligible_reason) }}
  </div>
  <div v-if="ctx.queuedHere(g, s)" class="pa-queue">{{ ctx.queueNote.value }}</div>
</template>

<script setup>
import { computed, inject } from 'vue'
import { ElMessage } from 'element-plus'
import { useNarrow } from '../composables/useNarrow'
import { posName, t, tTags } from '../i18n'
import { positionState } from '../composables/positionState'

const props = defineProps({
  g: { type: Object, required: true },        // 岗位自带的场次，或一批统一分配
  s: { type: Object, required: true },        // 岗位
  showWhy: { type: Boolean, default: true },  // 桌面岗位表的「要求」列已经有提示
})
const ctx = inject('enrollCtx')
const narrow = useNarrow()

const enrollLabel = computed(() => t(props.s.is_placeholder ? ctx.enrollText(props.g)
  : props.s.remaining > 0 ? '选中' : '候补'))

const state = computed(() => positionState(props.g, props.s, ctx))
const mine = computed(() => (props.g.my_enrollment
  && props.g.my_enrollment.position_id === props.s.id ? props.g.my_enrollment : null))
// 同一批统一分配里已经报了别的（还没分到岗位，或分到了另一个）
const takenText = computed(() => {
  const p = props.g.positions.find(x => x.id === props.g.my_enrollment.position_id)
  return t('这个时段已报了「{0}」', [p ? posName(p) : t('待分配')])
})
</script>

<style scoped>
.pa { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.pa-why { margin-top: 8px; font-size: 12px; color: #e6a23c; }
.pa-clash { display: inline-flex; cursor: not-allowed; }
.pa-clash .el-button { pointer-events: none; }
.pa-queue { margin-top: 4px; font-size: 12px; color: #909399; }
</style>
