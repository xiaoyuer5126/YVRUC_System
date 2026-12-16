<!-- 手机上可以点开收起的分区标题。管理端一页常常堆着好几大块（名单、候补、
     退选、人员变动……），手机上从头划到尾才找得到要的那块；默认收起，只留
     一排标题，点哪块开哪块。
     电脑上原样显示标题文字，不能收起：宽屏一屏放得下，多一次点击只是麻烦。
     v-model 是「展开着没有」，分区内容由调用方按 `!narrow || 展开` 决定显示。 -->
<template>
  <button v-if="narrow" type="button" class="fold-title" :aria-expanded="modelValue"
          @click="emit('update:modelValue', !modelValue)">
    <slot />
    <el-icon class="fold-arrow" :class="{ open: modelValue }"><ArrowRight /></el-icon>
  </button>
  <span v-else><slot /></span>
</template>

<script setup>
import { ArrowRight } from '@element-plus/icons-vue'
import { useNarrow } from '../composables/useNarrow'

defineProps({ modelValue: { type: Boolean, default: false } })
const emit = defineEmits(['update:modelValue'])
const narrow = useNarrow()
</script>

<style scoped>
.fold-title { display: inline-flex; align-items: center; gap: 4px; padding: 0;
  border: 0; background: none; font: inherit; color: inherit; cursor: pointer; }
.fold-arrow { transition: transform .2s; }
.fold-arrow.open { transform: rotate(90deg); }
</style>
