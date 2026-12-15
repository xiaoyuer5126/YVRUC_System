<!-- 志愿者活动页上的一条培训 / 彩排，挂在它叫到的岗位下面，挂在哪里就说明谁要去。

     here：挂的这条岗位是不是本人报的。同一场培训挂在好几个岗位下面时，只在本人
     报的那条下面标「您需要参加」和请假按钮；挂在别的岗位下面也标，会让人以为
     自己也报了那条岗位。

     full：电脑上的岗位表格，多写名称与是否计时长；手机卡片只写时间地点。
     excuse：本人点「我无法参加 / 销假」，由页面去请假或销假。 -->
<template>
  <div class="att-item" :class="{ mine: own }">
    <el-tag size="small" effect="dark" :type="s.kind === 'training' ? 'success' : 'warning'">
      {{ t(s.kind_label) }}
    </el-tag>
    <b v-if="full">{{ s.name }}</b>
    <span>{{ tTime(s.time_text) }}</span>
    <span class="dim">{{ s.location || location || t('地点待定') }}</span>
    <span v-if="full" class="dim">{{ t(s.hours_mode === 'none' ? '不计时长' : '计入志愿时长') }}</span>
    <span v-if="s.hours_mode === 'fixed'" class="dim">{{ t('到场请扫码签到') }}</span>
    <span v-if="s.note" class="dim">{{ t('备注：{0}', [s.note]) }}</span>
    <template v-if="own">
      <el-tag size="small" :type="s.excused ? 'info' : 'primary'" effect="plain">
        {{ t(s.excused ? '已请假' : (full ? '您需要参加' : '要参加')) }}
      </el-tag>
      <el-button size="small" link :type="s.excused ? 'primary' : 'warning'"
                 @click="emit('excuse', s)">
        {{ t(s.excused ? '销假' : '我无法参加') }}
      </el-button>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { t, tTime } from '../i18n'

const props = defineProps({
  s: { type: Object, required: true },
  location: { type: String, default: '' },   // 培训没填地点时用活动地点
  full: { type: Boolean, default: false },
  here: { type: Boolean, default: true },
})
const own = computed(() => props.s.mine && props.here)
const emit = defineEmits(['excuse'])
</script>
