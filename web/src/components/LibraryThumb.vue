<!-- 资料库宫格里的缩略图：缩略图要鉴权，带着请求头取回来再显示。 -->
<template>
  <div class="lt">
    <img v-if="url" :src="url" alt="">
  </div>
</template>

<script setup>
import { useAuthedImage } from '../composables/authedImage'

const props = defineProps({ src: { type: String, required: true } })
const url = useAuthedImage(() => props.src)
</script>

<style scoped>
.lt { background: var(--el-fill-color-light); }
.lt img { width: 100%; height: 100%; object-fit: cover; display: block; }
</style>
