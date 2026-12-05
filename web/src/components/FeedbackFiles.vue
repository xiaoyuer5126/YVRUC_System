<!-- 反馈的截图和附件：图片交给 FeedbackShots 显示缩略图；PDF、Word、Excel 显示文件名，
     点了下载（download 先换一次性票据，直链不凭 cookie 放行）。 -->
<template>
  <div v-if="files.length" class="ff">
    <FeedbackShots v-if="images.length" :images="images" />
    <div v-for="f in docs" :key="f.id" class="doc">
      <el-icon><Document /></el-icon>
      <el-link type="primary" underline="never" @click="download(f.url)">{{ f.title }}</el-link>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { Document } from '@element-plus/icons-vue'
import { download } from '../api'
import FeedbackShots from './FeedbackShots.vue'

const props = defineProps({ files: { type: Array, default: () => [] } })
// 图片还是文档按文件名后缀分：后端存的标题保留了扩展名
const isImage = f => /\.(png|jpe?g|webp)$/i.test(f.title || '')
const images = computed(() => props.files.filter(isImage))
const docs = computed(() => props.files.filter(f => !isImage(f)))
</script>

<style scoped>
.ff { display: flex; flex-direction: column; gap: 8px; }
.doc { display: flex; align-items: center; gap: 4px; min-width: 0; word-break: break-all; }
</style>
