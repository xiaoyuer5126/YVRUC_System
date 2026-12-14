<!-- 「平台设置」页的「平台公告」页签 -->
<template>
  <div>
    <p class="dim page-note">
      启用后，在用户登录平台时弹出。修改公告不会立即提醒用户，只有下次登录时弹出。
    </p>
    <el-card shadow="never" v-loading="loading">
      <el-form label-position="top">
        <el-form-item label="标题">
          <el-input v-model="form.title" maxlength="60" show-word-limit placeholder="如：试运行期间欢迎反馈" />
        </el-form-item>
        <el-form-item label="正文">
          <el-input v-model="form.body" type="textarea" :rows="8" maxlength="2000" show-word-limit
                    placeholder="支持换行；以 http:// 或 https:// 开头的网址会显示成链接" />
        </el-form-item>
        <el-form-item label="附件">
          <div class="att">
            <div v-for="f in files" :key="f.id" class="att-row">
              <el-link type="primary" @click="download(`/api/materials/${f.id}`)">{{ f.title }}</el-link>
              <span class="dim">{{ fmtSize(f.size) }}</span>
              <el-button link type="danger" @click="removeFile(f)">删除</el-button>
            </div>
            <div class="att-row">
              <el-button size="small" :loading="uploading" :disabled="files.length >= MAX_FILES"
                         @click="picker.click()">上传附件</el-button>
              <input ref="picker" type="file" multiple hidden :accept="ACCEPT" @change="onPick" />
            </div>
            <div class="dim">最多 5 个，支持 PDF、Word、Excel、PPT、图片，单个不超过 20MB；登录后可下载</div>
          </div>
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="form.enabled" active-text="登录时弹出" />
        </el-form-item>
      </el-form>
      <div class="foot">
        <span class="dim" v-if="meta.updated_at">
          {{ meta.updated_by_name || '管理员' }} 最后修改于 {{ fmtDT(meta.updated_at) }}
        </span>
        <div class="btn-row">
          <el-button :disabled="!form.title.trim() || !form.body.trim()" @click="preview = true">预览</el-button>
          <el-button type="primary" :loading="saving" @click="save">保存</el-button>
        </div>
      </div>
    </el-card>

    <AnnouncementDialog v-model="preview" :title="form.title" :body="form.body" :files="files" />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, download, fmtDT } from '../api'
import AnnouncementDialog from '../components/AnnouncementDialog.vue'

const loading = ref(false)
const saving = ref(false)
const preview = ref(false)
const form = ref({ title: '', body: '', enabled: false })
const meta = ref({})

function fill(d) {
  form.value = { title: d.title, body: d.body, enabled: d.enabled }
  meta.value = d
  files.value = d.files || []
}

// —— 附件：传上来、删掉都立即生效，不用再点保存 ——
const MAX_FILES = 5
const MAX_MB = 20
const ACCEPT = '.pdf,.docx,.xlsx,.pptx,.png,.jpg,.jpeg,.webp'
const files = ref([])
const uploading = ref(false)
const picker = ref(null)

function fmtSize(n) {
  return n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)}MB` : `${Math.ceil(n / 1024)}KB`
}

async function onPick(e) {
  const picked = [...e.target.files]
  e.target.value = ''          // 清掉，同一份文件删了再传还能选
  if (!picked.length) return
  if (files.value.length + picked.length > MAX_FILES) {
    return ElMessage.warning('最多上传 5 个附件')
  }
  if (picked.some(f => f.size > MAX_MB * 1024 * 1024)) {
    return ElMessage.warning('附件单份不能超过 20MB')
  }
  const body = new FormData()
  for (const f of picked) body.append('files', f)
  uploading.value = true
  try {
    // 只换附件列表：标题正文可能正改到一半还没保存，不能被服务器上的旧版盖掉
    files.value = (await api.post('/api/staff/announcement/files', body)).files
    ElMessage.success('已上传')
  } finally { uploading.value = false }
}

async function removeFile(f) {
  try {
    await ElMessageBox.confirm(`删除附件「${f.title}」？`, '删除附件',
                               { confirmButtonText: '删除', type: 'warning' })
  } catch { return }
  files.value = (await api.del(`/api/staff/announcement/files/${f.id}`)).files
  ElMessage.success('已删除')
}

async function load() {
  loading.value = true
  try {
    fill(await api.get('/api/staff/announcement'))
  } finally { loading.value = false }
}

async function save() {
  saving.value = true
  try {
    fill(await api.put('/api/staff/announcement', form.value))
    ElMessage.success(form.value.enabled ? '已保存，用户下次登录时弹出' : '已保存，公告未启用')
  } finally { saving.value = false }
}

onMounted(load)
</script>

<style scoped>
.foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.foot .btn-row { margin-left: auto; }
.att { display: flex; flex-direction: column; gap: 4px; width: 100%; }
.att-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
</style>
