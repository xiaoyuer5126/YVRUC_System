<!-- 完善/修改个人信息。顶栏菜单和报名被拦截时都用它，校验只有这一份。 -->
<template>
  <el-dialog v-model="visible"
             :title="t(forced ? '完善个人信息' : '修改个人信息')"
             width="460px"
             :close-on-click-modal="!forced"
             :close-on-press-escape="!forced"
             :show-close="!forced"
             :before-close="guardProfile" @opened="guardProfile.snap">
    <el-alert v-if="forced" type="warning" :closable="false"
              :title="t('请先补全以下报名信息')" />
    <!-- 升学换了学号的人第一次登录新学号就落在这里：先转接，资料用旧账号的补上 -->
    <div v-if="auth.user?.user_type === 'student'" class="transfer">
      <span class="dim">{{ t('在本平台有旧账号的，可点此转接') }}</span>
      <el-button link type="primary" size="small" @click="transferDialog.open()">
        {{ t('转接旧账号') }}
      </el-button>
    </div>
    <el-form label-width="82px">
      <el-form-item :label="t('手机号')" required>
        <el-input v-model="form.phone" :placeholder="t('11 位手机号')" maxlength="11" />
      </el-form-item>
      <el-form-item :label="t('微信号')" required>
        <el-input v-model="form.wechat" :placeholder="t('请输入微信号')" maxlength="64" />
        <!-- 只提示不校验：初始号也是能加上的，拦下来反而挡住一部分人 -->
        <div class="dim">{{ t('注意：以 wxid_ 开头的初始微信号无法通过搜索添加') }}</div>
      </el-form-item>
      <el-form-item :label="t('校区')" required>
        <!-- 学校接口里没有校区，只能本人选。它是招募范围的筛选项：不选的人
             会在「限校区」的活动上被静默挡掉，所以这里必填 -->
        <el-select v-model="form.campus" :placeholder="t('请选择所在校区')" style="width:100%">
          <el-option v-for="c in campuses" :key="c" :value="c" :label="t(c)" />
        </el-select>
      </el-form-item>

      <el-form-item v-if="!form.no_mainland_id" :label="t('身份证号')"
                    :required="!hasIdOnFile">
        <!-- 已填过的只显示脱敏值，想改再点「修改」——否则看起来像没填 -->
        <div v-if="hasIdOnFile && !editingId" class="filled">
          <span class="mono">{{ maskedId }}</span>
          <el-button link type="primary" size="small" @click="editingId = true">{{ t('修改') }}</el-button>
        </div>
        <div v-else style="width:100%">
          <el-input v-model="form.id_card" maxlength="18"
                    :placeholder="t(hasIdOnFile ? '输入新的 18 位身份证号' : '18 位身份证号')" />
          <el-button v-if="hasIdOnFile" link size="small"
                     @click="editingId = false; form.id_card = ''">{{ t('取消修改') }}</el-button>
        </div>
      </el-form-item>

      <el-form-item label="">
        <el-checkbox :model-value="form.no_mainland_id" class="wrap-check"
                     @update:model-value="toggleNoId">{{ t('我没有内地居民身份证号（港澳台学生／留学生）') }}</el-checkbox>
      </el-form-item>
    </el-form>
    <VbRegisterTip v-if="forced" />
    <p class="dim" style="margin:0">{{ t('信息仅用于志愿服务组织联络，身份证号仅用于时长录入，不对外展示') }}</p>
    <!-- 测试通知：查自己收不收得到平台的企业微信消息。和「保存」无关，点它不动表单 -->
    <div class="test-notify">
      <el-button size="small" type="primary" plain :loading="testing"
                 @click="sendTest">{{ t('发送测试通知') }}</el-button>
      <span class="dim">{{ t('给自己发一条测试消息，检查能否收到平台的微信通知') }}</span>
    </div>
    <TransferDialog ref="transferDialog" @done="fill" />
    <template #footer>
      <el-button v-if="!forced" @click="visible = false">{{ t('取消') }}</el-button>
      <el-button type="primary" :loading="saving" @click="save">{{ t('保存') }}</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useCloseGuard } from '../composables/closeGuard'
import { api } from '../api'
import { auth, saveUser } from '../store'
import TransferDialog from './TransferDialog.vue'
import VbRegisterTip from './VbRegisterTip.vue'
import { t } from '../i18n'

const emit = defineEmits(['saved'])

const visible = ref(false)
const forced = ref(false)
const saving = ref(false)
const editingId = ref(false)
const form = ref({ phone: '', wechat: '', campus: '', id_card: '', no_mainland_id: false })
const guardProfile = useCloseGuard(() => form.value)
const campuses = ref([])
const transferDialog = ref(null)

const maskedId = computed(() => auth.user?.id_card_masked || '')
const hasIdOnFile = computed(() => !!maskedId.value)

// 表单按当前账号的资料填。转接旧账号后再调一次：新账号空着的项已用旧账号的补上
function fill() {
  form.value = {
    phone: auth.user?.phone || '',
    wechat: auth.user?.wechat || '',
    campus: auth.user?.campus || '',
    id_card: '',                       // 永远不回填原号，只发改动
    no_mainland_id: !!auth.user?.no_mainland_id,
  }
  editingId.value = false
}

// 打开对话框。forced=true 时不可关闭（资料没补全就不能报名）
async function open(isForced = false) {
  fill()
  forced.value = isForced
  visible.value = true
  if (!campuses.value.length) {
    // 选项以后端 /api/auth/constants 为准，别在这里抄第二份（同 store.js）。
    // 只取一次，之后开这个对话框不再等网络。
    const c = await api.get('/api/auth/constants', { silent: true })
    campuses.value = c.campuses || []
  }
}
defineExpose({ open })

// 点完说结果：企业微信送没送到由后端当场问消息中心（2026-12-18 负责人定的文案）
const testing = ref(false)
const TEST_RESULT = {
  sent: ['success', '测试通知已发出，请查看微信企业号-消息中心'],
  no_account: ['warning', '消息中心未找到您的微信账号，请确认已用本人学号加入学校企业微信'],
  failed: ['error', '微信推送失败，请稍后再试；仍收不到可在「意见反馈」中提出'],
  site_only: ['info', '已发到平台「消息通知」。当前未开启企业微信推送。'],
}
async function sendTest() {
  testing.value = true
  try {
    const d = await api.post('/api/me/test-notification', {}, { skipErrorToast: true })
    const [type, text] = TEST_RESULT[d.outcome] || TEST_RESULT.failed
    ElMessage({ type, message: t(text), duration: 6000 })
  } catch (e) {
    // 10 分钟内再点：后端说还要等几分钟
    if (e.status === 429) ElMessage.warning(e.message)
    else ElMessage.error(e.message || t('微信推送失败，请稍后再试；仍收不到可在「意见反馈」中提出'))
  } finally {
    testing.value = false
  }
}

// 勾「没有内地居民身份证号」会清空身份证号（后端存成空）。填完号码顺手勾到下一个
// 选项的人不少，已经填了（输入框里有字，或之前存过）就先确认；没填的直接切换。
async function toggleNoId(on) {
  const hasId = !!form.value.id_card.trim() || hasIdOnFile.value
  if (on && hasId) {
    try {
      await ElMessageBox.confirm(t('您已输入身份证号，确定没有内地居民身份证号吗？'),
        t('提示'), { type: 'warning', confirmButtonText: t('确定'), cancelButtonText: t('取消') })
    } catch {
      return
    }
  }
  form.value.no_mainland_id = on
  if (on) {
    form.value.id_card = ''
    editingId.value = false
  }
}

async function save() {
  const phone = form.value.phone.trim()
  const wechat = form.value.wechat.trim()
  const campus = form.value.campus
  const idCard = form.value.id_card.trim().toUpperCase()
  const noId = form.value.no_mainland_id

  if (!phone || !wechat) return ElMessage.warning(t('手机号与微信号均为必填项'))
  if (!campus) return ElMessage.warning(t('请选择所在校区'))
  if (!/^1[3-9]\d{9}$/.test(phone)) return ElMessage.warning(t('手机号格式不正确'))
  if (!noId) {
    // 已填过且没点「修改」→ 留空提交表示这一项不动
    const mustFill = !hasIdOnFile.value || editingId.value
    if (mustFill && !/^\d{17}[\dX]$/.test(idCard)) {
      return ElMessage.warning(t('身份证号应为 18 位（末位可为 X）'))
    }
  }

  saving.value = true
  try {
    const d = await api.put('/api/me/profile', {
      phone, wechat, campus, id_card: noId ? '' : idCard, no_mainland_id: noId,
    })
    saveUser(d.user)
    const wasForced = forced.value
    visible.value = false
    ElMessage.success(t(wasForced ? '个人资料已完善，现在可以报名志愿活动了'
                                  : '个人信息已更新'))
    emit('saved', d.user)
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.id-row { display: flex; align-items: center; gap: 12px; }
.transfer { display: flex; align-items: center; gap: 8px; margin: 12px 0; flex-wrap: wrap; }
.mono { font-family: ui-monospace, monospace; letter-spacing: .5px; }
.filled { display: flex; align-items: center; gap: 12px; }
.test-notify { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
               margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--el-border-color); }
/* 选项文字比输入框宽：el-checkbox 默认不换行、定高 32px，放开让它折行 */
.wrap-check { height: auto; white-space: normal; align-items: flex-start; }
.wrap-check :deep(.el-checkbox__input) { margin-top: 4px; }
.wrap-check :deep(.el-checkbox__label) { line-height: 1.6; }
</style>
