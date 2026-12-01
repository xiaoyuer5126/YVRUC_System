<!-- 学号变更后转接旧账号：填旧学号和旧账号登记的微信号、身份证号，对上了就往
     旧账号的手机号发验证码，输对即转。入口在资料对话框顶上（新账号第一次登录
     必经那里）。收不到验证码的，按提示找管理员手动转接。 -->
<template>
  <el-dialog v-model="visible" :title="t('转接旧账号')" :width="narrow ? '94%' : '460px'"
             append-to-body :close-on-click-modal="false">
    <p class="dim lead">
      {{ t('本校升学后学号变更的，可将旧学号下的报名、签到、时长等记录转入当前账号。转接后旧学号停用。') }}
    </p>
    <el-form label-width="96px" @submit.prevent>
      <template v-if="!sentTo">
        <el-form-item :label="t('旧学号')" required>
          <el-input v-model="form.old_student_id" maxlength="32" />
        </el-form-item>
        <el-form-item :label="t('旧账号微信号')" required>
          <el-input v-model="form.wechat" maxlength="64"
                    :placeholder="t('在平台上填写的微信号')" />
        </el-form-item>
        <el-form-item :label="t('身份证号')">
          <el-input v-model="form.id_card" maxlength="18"
                    :placeholder="t('旧账号已填写身份证号的，此处必填')" />
        </el-form-item>
      </template>
      <template v-else>
        <p class="sent">{{ t('验证码已发送至旧账号登记的手机号 {0}，{1} 分钟内有效。', [sentTo, ttl]) }}</p>
        <el-form-item :label="t('验证码')" required>
          <el-input v-model="code" maxlength="6" inputmode="numeric" />
        </el-form-item>
        <el-button link type="primary" size="small" :loading="checking" @click="check">
          {{ t('重新发送') }}
        </el-button>
      </template>
    </el-form>
    <p class="dim">{{ t('旧手机号已停用、无法接收验证码的，请联系管理员转接。') }}</p>
    <template #footer>
      <el-button @click="visible = false">{{ t('取消') }}</el-button>
      <el-button v-if="!sentTo" type="primary" :loading="checking" @click="check">
        {{ t('获取验证码') }}
      </el-button>
      <el-button v-else type="primary" :loading="confirming" @click="confirm">
        {{ t('确认转接') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { auth } from '../store'
import { t } from '../i18n'
import { useNarrow } from '../composables/useNarrow'

const emit = defineEmits(['done'])
const narrow = useNarrow()
const visible = ref(false)
const form = ref({ old_student_id: '', wechat: '', id_card: '' })
const code = ref('')
const sentTo = ref('')
const ttl = ref(10)
const checking = ref(false)
const confirming = ref(false)

function open() {
  form.value = { old_student_id: '', wechat: '', id_card: '' }
  code.value = ''
  sentTo.value = ''
  visible.value = true
}
defineExpose({ open })

async function check() {
  const body = {
    old_student_id: form.value.old_student_id.trim(),
    wechat: form.value.wechat.trim(),
    id_card: form.value.id_card.trim().toUpperCase(),
  }
  if (!body.old_student_id || !body.wechat) return ElMessage.warning(t('请填写旧学号和微信号'))
  checking.value = true
  try {
    const d = await api.post('/api/me/transfer/check', body)
    sentTo.value = d.masked_phone
    ttl.value = d.ttl_minutes
  } catch { /* 原因已由 api 层弹出提示 */ } finally {
    checking.value = false
  }
}

async function confirm() {
  if (!code.value.trim()) return ElMessage.warning(t('请输入验证码'))
  confirming.value = true
  try {
    const d = await api.post('/api/me/transfer/confirm', { code: code.value.trim() })
    auth.user = d.user
    localStorage.setItem('yvruc_user', JSON.stringify(d.user))
    visible.value = false
    ElMessage.success(t('转接完成，旧账号的记录已转入当前账号'))
    emit('done', d.user)
  } catch { /* 原因已由 api 层弹出提示 */ } finally {
    confirming.value = false
  }
}
</script>

<style scoped>
.lead { margin: 0 0 12px; line-height: 1.6; }
.sent { margin: 0 0 12px; line-height: 1.6; }
</style>
