<!-- 管理员手动转接账号：给收不到验证码（旧手机号停用了）的同学用。
     核对什么材料由管理员和本人线下沟通，平台只管转。先看一眼两边是谁、
     旧账号上有多少记录，再确认。规则和本人自助转接一样（backend/account_merge.py）。 -->
<template>
  <el-card shadow="never">
    <p class="dim page-note">
      学号变更后，本人在新账号的「完善个人信息」里可以自助转接（短信验证码发到旧账号的手机号）。
      旧手机号停用、收不到验证码的，线下核实身份后在这里转。转接后旧学号不能再登录，
      旧账号的身份、值班、活动管理者不随之转移，需要的请到角色管理里给新账号。
    </p>
    <el-form label-position="top" class="tf-form" @submit.prevent>
      <div class="tf-row">
        <el-form-item label="旧学号">
          <el-input v-model="oldSid" maxlength="32" @input="info = null" />
        </el-form-item>
        <el-form-item label="新学号">
          <el-input v-model="newSid" maxlength="32" @input="info = null" />
        </el-form-item>
      </div>
      <el-button :loading="loading" @click="preview">查看</el-button>
    </el-form>

    <div v-if="info" class="tf-info">
      <el-descriptions :column="narrow ? 1 : 2" border size="small">
        <el-descriptions-item label="旧账号">{{ info.old.name }}（{{ info.old.student_id }}）· {{ info.old.college }}</el-descriptions-item>
        <el-descriptions-item label="新账号">{{ info.new.name }}（{{ info.new.student_id }}）· {{ info.new.college }}</el-descriptions-item>
        <el-descriptions-item label="旧账号记录" :span="narrow ? 1 : 2">
          {{ Object.entries(info.counts).map(([k, v]) => `${k} ${v}`).join('，') }}
        </el-descriptions-item>
        <el-descriptions-item v-if="info.roles" label="旧账号身份" :span="narrow ? 1 : 2">
          {{ info.roles }}（不随转接转移）
        </el-descriptions-item>
        <el-descriptions-item v-if="info.conflict_shifts" label="重复报名" :span="narrow ? 1 : 2">
          两个账号在 {{ info.conflict_shifts }} 个场次都有报名，转接时各留进度靠后的一条
        </el-descriptions-item>
      </el-descriptions>
      <div class="foot">
        <el-button type="primary" :loading="saving" @click="transfer">确认转接</el-button>
      </div>
    </div>
  </el-card>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { useNarrow } from '../composables/useNarrow'

const narrow = useNarrow()
const oldSid = ref('')
const newSid = ref('')
const info = ref(null)
const loading = ref(false)
const saving = ref(false)

async function preview() {
  if (!oldSid.value.trim() || !newSid.value.trim()) return ElMessage.warning('请填写新旧两个学号')
  loading.value = true
  try {
    const q = new URLSearchParams({ old_student_id: oldSid.value.trim(),
                                    new_student_id: newSid.value.trim() })
    info.value = await api.get(`/api/staff/transfer/preview?${q}`)
  } catch { /* 原因已由 api 层弹出提示 */ } finally { loading.value = false }
}

async function transfer() {
  const ok = await ElMessageBox.confirm(
    `把 ${info.value.old.name}（${info.value.old.student_id}）的记录转接到新学号 ${info.value.new.student_id}？转接后旧学号不能再登录。`,
    '确认转接', { type: 'warning', confirmButtonText: '转接', cancelButtonText: '取消' })
    .then(() => true, () => false)
  if (!ok) return
  saving.value = true
  try {
    await api.post('/api/staff/transfer', { old_student_id: info.value.old.student_id,
                                            new_student_id: info.value.new.student_id })
    ElMessage.success('已转接')
    info.value = null
    oldSid.value = newSid.value = ''
  } catch { /* 原因已由 api 层弹出提示 */ } finally { saving.value = false }
}
</script>

<style scoped>
.tf-form { max-width: 720px; }
.tf-row { display: flex; gap: 16px; flex-wrap: wrap; }
.tf-row .el-form-item { flex: 1; min-width: 200px; }
.tf-info { margin-top: 16px; max-width: 720px; }
.foot { display: flex; justify-content: flex-end; margin-top: 12px; }
</style>
