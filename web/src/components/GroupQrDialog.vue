<!-- 志愿者联络群二维码。报名成功/候补转正/录取时弹一次，之后在「我的报名」里点开看。
     open 传二维码的文件编号；图要鉴权，带凭据取回来（见 composables/authedImage）。
     岗位设了岗位群的，总群码下面再显示岗位群码（posQr、posLabel）；「我的报名」里
     点「岗位群」只传岗位群这一份。 -->
<template>
  <el-dialog v-model="visible" :title="t('志愿者联络群')" width="380" align-center>
    <div class="qr-box">
      <template v-if="qr">
        <img v-if="src" :src="src" :alt="t('志愿者联络群二维码')" />
        <p class="title">{{ title }}</p>
        <p class="dim">{{ t('请扫码加入志愿者联络群，入群后把昵称改为') }}<b>{{ t('姓名+电话') }}</b>{{ t('，方便负责人统计联系。') }}</p>
      </template>
      <div v-if="posQr" :class="{ 'pos-part': qr }" data-test="pos-group-qr">
        <img v-if="posSrc" :src="posSrc" :alt="t('岗位群')" />
        <p class="title">{{ t('岗位群：{0}', [posLabel]) }}</p>
        <p v-if="qr" class="dim">{{ t('请同时加入活动联络群和岗位群。') }}</p>
      </div>
      <p class="dim">{{ t('二维码可在「我的报名」中随时查看。') }}</p>
    </div>
    <template #footer>
      <el-button type="primary" @click="visible = false">{{ t('知道了') }}</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { useQrImage } from '../composables/authedImage'
import { t } from '../i18n'

const visible = ref(false)
const qr = ref('')
const src = useQrImage(() => qr.value)
const posQr = ref('')
const posSrc = useQrImage(() => posQr.value)
const posLabel = ref('')
const title = ref('')

function open({ qr: image, title: name, posQr: posImage = '', posLabel: label = '' }) {
  if (!image && !posImage) return
  qr.value = image || ''
  posQr.value = posImage || ''
  posLabel.value = label || ''
  title.value = name || ''
  visible.value = true
}
defineExpose({ open })
</script>

<style scoped>
.qr-box { text-align: center; }
.qr-box img { width: 200px; height: 200px; object-fit: contain;
              border: 1px solid #eceef1; border-radius: 10px; }
.title { margin: 12px 0 4px; font-weight: 600; }
.qr-box .dim { margin: 4px 0; line-height: 1.5; }
.pos-part { margin-top: 16px; padding-top: 16px; border-top: 1px solid #eceef1; }
</style>
