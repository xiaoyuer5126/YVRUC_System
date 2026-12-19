<!-- 首页「今天要参加的」：今天有班才出现，一班一行。
     签到还没开时写几点开始，开了直接放签到按钮，签到后写几点起能签退。
     窗口没开的时候首页什么都不说，人不知道什么时候该回来——这张卡就是答这个的。
     数据和活动详情的签到按钮同一份（composables/signNow.js）。 -->
<template>
  <div v-if="signNow.today.length" class="today-card">
    <div class="today-head">{{ t('今天要参加的') }}</div>
    <div v-for="x in signNow.today" :key="x.enrollment_id" class="today-item">
      <div>{{ x.activity_title }} · {{ x.name }}</div>
      <div class="dim">{{ x.time }}<template v-if="x.place"> · {{ x.place }}</template></div>
      <div v-if="x.checkout_at" class="today-ok">{{ t('已签退') }}</div>
      <div v-else-if="x.action === 'wait'" class="today-ok">
        {{ t('已签到，{0} 起可签退', [hhmm(x.checkout_from)]) }}
      </div>
      <el-button v-else-if="x.action === 'checkin' || x.action === 'checkout'"
                 class="today-btn" :size="narrow ? 'default' : 'small'" :type="x.action === 'checkout' ? 'warning' : 'primary'"
                 :loading="signNow.busy" @click="go(x)">{{ signButtonText(x) }}</el-button>
      <div v-else-if="x.sign_from" class="today-when">{{ t('{0} 开始签到', [hhmm(x.sign_from)]) }}</div>
    </div>
    <ScanCheckinDialog v-model="scanVisible" :action="scanLabel" @done="refreshSignNow" />
  </div>
</template>

<script setup>
import { ref } from 'vue'
import ScanCheckinDialog from './ScanCheckinDialog.vue'
import { useNarrow } from '../composables/useNarrow'
import { t } from '../i18n'
import { geoSign, hhmm, refreshSignNow, signButtonText, signNow } from '../composables/signNow'

const narrow = useNarrow()
const scanVisible = ref(false)
const scanLabel = ref('签到')

function go(x) {
  if (x.method === 'scan') {
    scanLabel.value = x.action === 'checkout' ? '签退' : '签到'
    scanVisible.value = true
    return
  }
  geoSign(x.enrollment_id, x.action)
}
</script>

<style scoped>
.today-card {
  background: #fff; border: 1px solid #efced4; border-radius: 8px;
  padding: 12px; margin-bottom: 12px;
}
.today-head { font-weight: 600; margin-bottom: 4px; }
.today-item + .today-item { border-top: 1px dashed #eceef1; margin-top: 8px; padding-top: 8px; }
.today-item .dim { font-size: 13px; }
.today-ok { font-size: 13px; color: var(--el-color-success); }
.today-when { font-size: 13px; color: var(--el-color-primary); }
.today-btn { width: 100%; margin-top: 8px; }
</style>
