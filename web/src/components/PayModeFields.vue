<!-- 活动的报酬方式与整场统一选择时的劳务备注：活动基本信息表单和「时长管理」
     页的修改弹窗共用。补记录活动没有岗位，不给「按岗位分别选择」。 -->
<template>
  <el-form-item label="报酬方式">
    <el-radio-group v-model="f.pay_mode" class="pay-modes">
      <el-radio v-for="m in shown" :key="m.code" :value="m.code">
        <div>{{ m.label }}</div>
        <div class="dim">{{ m.desc }}</div>
      </el-radio>
    </el-radio-group>
    <div class="dim">党校同学仅记志愿时长；截止前未确认的，按志愿时长记。</div>
  </el-form-item>
  <el-form-item v-if="f.pay_mode === 'whole'" label="劳务备注" required>
    <el-input v-model="f.pay_note" maxlength="256" show-word-limit
              placeholder="标准与发放方式：如 100 元/天，按实际服务时间计算" />
  </el-form-item>
</template>

<script setup>
import { computed } from 'vue'
import { PAY_MODES } from '../composables/activityForm'

const props = defineProps({
  modelValue: { type: Object, required: true },   // 含 pay_mode、pay_note
  record: { type: Boolean, default: false },      // 补记录活动
})
const f = computed(() => props.modelValue)
const shown = computed(() => PAY_MODES.filter(m => !props.record || m.code !== 'position'))
</script>

<style scoped>
.pay-modes { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; }
.pay-modes :deep(.el-radio) { height: auto; align-items: flex-start; white-space: normal; margin-right: 0; }
.pay-modes :deep(.el-radio__input) { padding-top: 4px; }
</style>
