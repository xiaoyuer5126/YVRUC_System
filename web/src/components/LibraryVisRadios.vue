<!-- 资料库的「可见范围」：全体正式志愿者 / 指定岗位（勾岗位）/ 仅管理者（志愿者传的是「仅管理者和上传人」）。 -->
<template>
  <div>
    <el-radio-group :model-value="vis" class="col" @update:model-value="v => emit('update:vis', v)">
      <el-radio value="all">{{ t('全体正式志愿者') }}</el-radio>
      <el-radio value="posts">{{ t('指定岗位') }}</el-radio>
      <el-radio value="admin">{{ privateLabel }}</el-radio>
    </el-radio-group>
    <el-checkbox-group v-if="vis === 'posts'" :model-value="posts" class="posts"
                       @update:model-value="v => emit('update:posts', v)">
      <el-checkbox v-for="p in options" :key="p.id" :value="p.id">{{ p.name }}</el-checkbox>
    </el-checkbox-group>
    <div v-if="vis === 'posts' && !options.length" class="tip">{{ t('本活动还没有岗位') }}</div>
  </div>
</template>

<script setup>
import { t } from '../i18n'

defineProps({
  vis: { type: String, default: 'all' },
  posts: { type: Array, default: () => [] },
  options: { type: Array, default: () => [] },
  privateLabel: { type: String, default: '' },
})
const emit = defineEmits(['update:vis', 'update:posts'])
</script>

<style scoped>
.col { display: flex; flex-direction: column; align-items: flex-start; }
.posts { display: flex; flex-wrap: wrap; gap: 4px 12px; margin: 4px 0 8px 24px; }
.tip { font-size: 12px; color: var(--el-text-color-secondary); margin: 4px 0 0 24px; }
</style>
