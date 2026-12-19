<!-- 定位签到/签退没成功：原因 + 「仍签不上，请联系活动管理者补签。」
     要点「知道了」才关：一闪而过的提示在现场没人看得清，人只会一遍遍地点。
     首页卡片、「我的报名」、活动详情三处共用这一个（见 composables/signNow.js）。 -->
<template>
  <el-dialog :model-value="!!signNow.fail" :title="signNow.fail?.title || ''"
             :width="dialogWidth('400px')" append-to-body @close="signNow.fail = null">
    <p class="sign-fail-text">{{ signNow.fail?.text }}</p>
    <p class="sign-fail-text">{{ t('仍签不上，请联系活动管理者补签。') }}</p>
    <template #footer>
      <el-button @click="signNow.fail = null">{{ t('知道了') }}</el-button>
      <el-button type="primary" @click="retry">{{ t('重试') }}</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { signNow } from '../composables/signNow'
import { dialogWidth } from '../composables/useNarrow'
import { t } from '../i18n'

function retry() {
  const again = signNow.fail?.retry
  signNow.fail = null
  again?.()
}
</script>

<style scoped>
.sign-fail-text { margin: 0 0 8px; line-height: 1.6; }
</style>
