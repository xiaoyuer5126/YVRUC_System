<!-- 用户协议与隐私政策的同意框。本人同意过的版本和当前版本（legal/index.js 的
     LEGAL_VERSION）对不上就弹（由 MainLayout 判断后传 open）：第一次进平台、或者协议改版之后。关不掉，只能
     同意或退出登录——没同意就用平台，等于没问过。两份正文在新标签页里打开，
     看完回来勾选，这边弹窗还在。 -->
<template>
  <el-dialog :model-value="open" :title="t('用户协议与隐私政策')" :width="narrow ? '94%' : '480px'"
             :show-close="false" :close-on-click-modal="false" :close-on-press-escape="false"
             append-to-body class="legal-consent">
    <p class="lead">
      {{ auth.user?.legal_version
        ? t('用户协议与隐私政策已更新，请阅读后重新确认。')
        : t('欢迎使用志愿服务管理平台。使用前请阅读用户协议与隐私政策，了解平台收集哪些信息、怎样使用。') }}
    </p>
    <div class="docs">
      <a v-for="d in docs" :key="d.path" :href="d.path" target="_blank" rel="noopener">
        {{ t('《{0}》', [t(d.title)]) }}
      </a>
    </div>
    <el-checkbox v-model="checked">{{ t('我已阅读并同意用户协议与隐私政策') }}</el-checkbox>
    <template #footer>
      <el-button @click="emit('decline')">{{ t('不同意并退出') }}</el-button>
      <el-button type="primary" :disabled="!checked" :loading="saving" @click="agree">
        {{ t('同意并继续') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { api } from '../api'
import { auth } from '../store'
import { t } from '../i18n'
import { LEGAL_DOCS, LEGAL_VERSION } from '../legal'
import { useNarrow } from '../composables/useNarrow'

defineProps({ open: { type: Boolean, default: false } })
const emit = defineEmits(['decline'])
const narrow = useNarrow()
const docs = Object.values(LEGAL_DOCS)
const checked = ref(false)
const saving = ref(false)

async function agree() {
  saving.value = true
  try {
    const d = await api.post('/api/me/legal-consent', { version: LEGAL_VERSION })
    auth.user = d.user
    localStorage.setItem('yvruc_user', JSON.stringify(d.user))
    checked.value = false
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.lead { margin: 0 0 12px; line-height: 1.6; }
.docs { display: flex; gap: 16px; margin-bottom: 12px; }
.docs a { color: var(--el-color-primary); }
</style>
