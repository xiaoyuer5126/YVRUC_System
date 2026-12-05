<!-- 上传位的虚线框：放在 el-upload 的默认插槽里，点它就是点上传。
     框里一行写「拖拽、粘贴或点击上传」加上传什么（what），下面一行小字是格式和大小要求（tip）。
     拖拽、粘贴本身由外面包着的 v-file-drop 处理；文件拖到上面时那一层带 data-file-drop=active，
     这里只跟着换样子、把字换成「松开即上传」。鼠标移到框上时字换成「按 Ctrl+V 粘贴到这里」：
     这时粘贴就进这个框（见 v-file-drop 的 paste），落点看得见。手机上没有拖拽，只写「点击上传」。
     card：图片卡片墙（list-type="picture-card"）里的那张加号卡片。 -->
<template>
  <div v-if="card" class="upload-card">
    <el-icon class="uc-plus"><Plus /></el-icon>
    <span v-if="narrow">{{ t('点击上传') }}</span>
    <template v-else>
      <span class="ub-idle">{{ t('拖拽、粘贴') }}<br>{{ t('或点击上传') }}</span>
      <span class="ub-hov">{{ t('按 Ctrl+V') }}<br>{{ t('粘贴到这里') }}</span>
      <span class="ub-drop">{{ t('松开即上传') }}</span>
    </template>
  </div>
  <div v-else class="upload-box" :class="{ small, busy: loading }">
    <span class="ub-ico">
      <el-icon :class="{ 'is-loading': loading }"><Loading v-if="loading" /><Upload v-else /></el-icon>
    </span>
    <div class="ub-text">
      <div v-if="loading" class="ub-t1">{{ t('正在上传…') }}</div>
      <div v-else-if="narrow" class="ub-t1"><em>{{ t('点击上传') }}</em>{{ what }}</div>
      <div v-else class="ub-t1">
        <span class="ub-idle">{{ t('拖拽、粘贴或') }}<em>{{ t('点击上传') }}</em>{{ what }}</span>
        <span class="ub-hov">{{ t('按 Ctrl+V 粘贴到这里') }}</span>
        <span class="ub-drop">{{ t('松开即上传') }}</span>
      </div>
      <div v-if="tip" class="ub-t2">{{ tip }}</div>
    </div>
  </div>
</template>

<script setup>
import { Loading, Plus, Upload } from '@element-plus/icons-vue'
import { useNarrow } from '../composables/useNarrow'
import { t } from '../i18n'

defineProps({
  what: { type: String, default: '' },
  tip: { type: String, default: '' },
  small: { type: Boolean, default: false },
  card: { type: Boolean, default: false },
  loading: { type: Boolean, default: false },
})
const narrow = useNarrow()
</script>

<style>
/* 不加 scoped：要按外层 v-file-drop 的状态换样子，还要把 el-upload 的触发区撑满一行 */
.upload-box {
  display: flex; align-items: center; gap: 12px; padding: 12px 16px;
  width: 100%; max-width: 420px; text-align: left;
  border: 1px dashed var(--el-border-color); border-radius: 6px;
  background: var(--el-bg-color, #fff); cursor: pointer;
  transition: border-color .15s, background-color .15s;
}
.upload-box.small { padding: 8px 12px; gap: 8px; }
.upload-box:hover { border-color: var(--el-color-primary); }
.upload-box.busy { cursor: progress; }
.ub-ico {
  flex: none; width: 32px; height: 32px; border-radius: 50%;
  display: grid; place-items: center; font-size: 16px;
  background: var(--el-color-primary-light-9); color: var(--el-color-primary);
}
.upload-box.small .ub-ico { width: 24px; height: 24px; font-size: 14px; }
.ub-text { min-width: 0; }
.ub-t1 { color: var(--el-text-color-primary); line-height: 1.5; }
.ub-t1 em { font-style: normal; color: var(--el-color-primary); }
.ub-t2 { color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.5; }
.ub-drop, .ub-hov { display: none; }
/* 鼠标停在框上：告诉人这时 Ctrl+V 就粘进这里 */
.upload-box:not(.busy):hover .ub-idle,
.el-upload--picture-card:hover .upload-card .ub-idle { display: none; }
.upload-box:not(.busy):hover .ub-hov,
.el-upload--picture-card:hover .upload-card .ub-hov { display: inline; color: var(--el-color-primary); }

.upload-card {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px;
  width: 100%; height: 100%; padding: 4px; text-align: center;
  color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.4;
}
.uc-plus { font-size: 24px; color: var(--el-text-color-placeholder); }

/* el-upload 外面那层撑满，框才能按自己的 max-width 排；卡片墙不动 */
.el-upload:has(> .upload-box) { display: flex; width: 100%; }

/* 文件拖到上传位上：框变色、字换成「松开即上传」；外层的整片虚线框收起来，只亮这一个框 */
[data-file-drop=active]:has(.upload-box, .upload-card) { outline: none; background: none; }
[data-file-drop=active] .upload-box,
[data-file-drop=active] .el-upload--picture-card {
  border-color: var(--el-color-primary); background: var(--el-color-primary-light-9);
}
[data-file-drop=active] .ub-idle, [data-file-drop=active] .ub-hov { display: none !important; }
[data-file-drop=active] .ub-drop { display: inline; color: var(--el-color-primary); }
[data-file-drop=active] .uc-plus { color: var(--el-color-primary); }
</style>
