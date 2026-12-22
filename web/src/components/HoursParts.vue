<!-- 一笔时长的明细：由哪几段组成（岗位 · 时段 · 小时，选了劳务的段带标签），
     外加管理者手动补录的那几段（kind="manual"，标签就是备注）。普通岗位一岗
     一场，标签就是岗位名，岗位名不再写第二遍；统一分配的标签是批名，后面跟
     分到的岗位。 -->
<template>
  <div v-if="parts?.length" class="parts">
    <div v-for="(p, i) in parts" :key="i" class="part">
      <span>{{ p.label ? t(p.label) : (p.kind === 'import' ? t('名单导入') : '') }}</span>
      <span v-if="p.time" class="dim">{{ tTime(p.time) }}</span>
      <span v-if="p.position && p.position !== p.label" class="dim">{{ p.position }}</span>
      <b>{{ p.hours }}h</b>
      <el-tag v-if="p.reward === 'pay'" size="small" effect="plain" type="warning">{{ t('劳务') }}</el-tag>
      <!-- 管理端、按岗位分别选择：手动加扣与调整段计入哪个岗位 -->
      <template v-if="anchorable && ADJUST.includes(p.kind)">
        <el-tooltip v-if="p.needs_anchor" placement="top"
                    content="该志愿者涉及多个岗位、培训或彩排，请指定本段时长计入哪一项；未指定的按志愿时长记">
          <el-tag size="small" type="warning">待指定</el-tag>
        </el-tooltip>
        <span v-else-if="p.anchor_label" class="dim">计入 {{ p.anchor_label }}</span>
        <el-tag v-else-if="p.pay_optional" size="small" effect="plain" type="info">可选劳务</el-tag>
        <el-button size="small" link type="primary" @click="$emit('anchor', p)">指定</el-button>
      </template>
      <!-- 只有管理者能删，而且只删得掉手动加的那几段：签到算出来的那些段是
           记录的依据，删了账就没了出处 -->
      <el-button v-if="removable && p.kind === 'manual'" size="small" link
                 type="danger" @click="$emit('remove', p)">{{ t('删除') }}</el-button>
    </div>
  </div>
  <span v-else class="dim">{{ t('没有明细') }}</span>
</template>

<script setup>
import { t, tTime } from '../i18n'

defineProps({
  parts: { type: Array, default: () => [] },
  removable: { type: Boolean, default: false },
  // 管理端：调整段可以指定计入哪个岗位（活动按岗位分别选择报酬方式时）
  anchorable: { type: Boolean, default: false },
})
defineEmits(['remove', 'anchor'])
const ADJUST = ['manual', 'override', 'appeal']
</script>

<style scoped>
.parts { display: flex; flex-direction: column; gap: 4px; font-size: 13px; }
.part { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; line-height: 1.6; }
.part b { color: var(--el-color-primary); }
</style>
