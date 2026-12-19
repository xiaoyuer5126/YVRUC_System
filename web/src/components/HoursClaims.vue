<!-- 校外时长补登：在校外自行报名参加的活动，本人登记、志愿北京对接部门审批，通过即
     计入志愿时长。这条账不属于任何平台活动（没有场次、报名、签到），所以单独
     一节，和上面按活动结的时长明细分开。
     平台设置里关闭受理时：没登记过的人整节不显示；登记过的只列已有记录，不给登记入口。 -->
<template>
  <el-card v-if="enabled || items.length" shadow="never" style="margin-top:16px">
    <template #header>
      <b>{{ t('校外时长补登') }}</b>
      <span v-if="enabled" class="dim" style="margin-left:8px">
        {{ t('在校外自行报名参加的志愿活动，登记后由{0}审批，通过即计入时长', [vbDept]) }}
      </span>
      <span v-else class="dim" style="margin-left:8px">
        {{ t('校外时长补登已暂停受理，已提交的登记照常审批') }}
      </span>
    </template>

    <div v-if="enabled" class="toolbar">
      <el-button type="primary" @click="openForm">{{ t('登记校外活动') }}</el-button>
      <span class="dim">
        {{ t('需填写活动名称、活动日期、时长、服务描述，并上传证明材料和本人活动照片') }}
      </span>
    </div>

    <DataCards v-if="narrow" :rows="items" title-key="title" :empty="t('还没有登记过校外时长')"
               :fields="[{ key: 'service_date', label: t('活动日期') },
                         { key: 'hours', label: t('申报时长'), format: v => v + 'h' },
                         { key: 'status_label', label: t('状态'), format: v => t(v) }]">
      <template #extra="{ row }">
        <el-tag size="small" :type="STATUS_TYPES[row.status]">{{ t(row.status_label) }}</el-tag>
      </template>
      <template #body="{ row }">
        <div v-if="row.status === 'approved'" class="dim">
          {{ t('计入 {0} 小时', [row.counted_hours]) }}
        </div>
        <div v-if="row.reply" class="dim">
          {{ t('{0}：{1}', [t(row.status === 'rejected' ? '驳回理由' : '说明'), row.reply]) }}
        </div>
      </template>
      <template #actions="{ row }">
        <el-button v-if="row.can_withdraw" size="small" type="danger" plain
                   @click="withdraw(row)">{{ t('撤回') }}</el-button>
        <span v-else class="dim">—</span>
      </template>
    </DataCards>

    <el-table v-else :data="items" :empty-text="t('还没有登记过校外时长')">
      <el-table-column :label="t('活动名称')" min-width="220">
        <template #default="{ row }">
          <b>{{ row.title }}</b>
          <div v-if="row.status === 'approved'" class="dim">{{ t('计入 {0} 小时', [row.counted_hours]) }}</div>
          <div v-if="row.reply" class="dim">
            {{ t('{0}：{1}', [t(row.status === 'rejected' ? '驳回理由' : '说明'), row.reply]) }}
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('活动日期')" width="120" prop="service_date" />
      <el-table-column :label="t('申报时长')" width="100">
        <template #default="{ row }">{{ row.hours }}h</template>
      </el-table-column>
      <el-table-column :label="t('状态')" width="110">
        <template #default="{ row }">
          <el-tag size="small" :type="STATUS_TYPES[row.status]">{{ t(row.status_label) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('操作')" width="90">
        <template #default="{ row }">
          <el-button v-if="row.can_withdraw" size="small" type="danger" link
                     @click="withdraw(row)">{{ t('撤回') }}</el-button>
          <span v-else class="dim">—</span>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="form.visible" :title="t('登记校外活动')"
               :width="narrow ? '94%' : '620px'" @closed="reset"
               :before-close="guardForm" @opened="guardForm.snap">
      <p class="dim">
        {{ t('仅可登记已完成的校外志愿活动。审批通过后计入志愿时长，并随「时长记录」报送志愿北京。') }}
      </p>
      <el-form label-width="88px">
        <el-form-item :label="t('活动名称')" required>
          <el-input v-model="form.title" maxlength="128" show-word-limit
                    :placeholder="t('例：XX 社区环保志愿服务')" />
        </el-form-item>
        <el-form-item :label="t('活动日期')" required>
          <el-date-picker v-model="form.day" type="date" value-format="YYYY-MM-DD"
                          :disabled-date="isFuture" :placeholder="t('参加活动的那一天')"
                          style="width:100%" />
        </el-form-item>
        <el-form-item :label="t('时长')" required>
          <el-input-number v-model="form.hours" :min="0.5" :max="rules.claim_hours_max" :step="0.5" />
          <span class="dim" style="margin-left:12px">{{ t('小时，按 0.5 小时填') }}</span>
        </el-form-item>
        <!-- 截图粘进服务描述框，当作证明材料（截图多是聊天记录、证明这一类） -->
        <el-form-item v-file-drop="{ input: proofInput }" :label="t('服务描述')" required>
          <el-input v-model="form.desc" type="textarea" :rows="4" maxlength="1000"
                    show-word-limit
                    :placeholder="t('服务内容、服务对象及大致过程（不少于 20 字）')" />
        </el-form-item>
        <el-form-item ref="proofsItem" v-file-drop :label="t('证明材料')" required>
          <el-upload v-model:file-list="form.proofs" :auto-upload="false" multiple
                     :limit="MAX_FILES" accept="image/png,image/jpeg,image/webp,application/pdf"
                     :on-change="f => onPick(f, 'proofs')"
                     :on-exceed="() => onExceed('证明材料')">
            <UploadBox small :what="t('证明材料')"
                       :tip="t('主办方出具的证明、盖章文件或服务记录，支持图片或 PDF，最多 {0} 份，每份不超过 {1}MB', [MAX_FILES, MAX_MB])" />
          </el-upload>
        </el-form-item>
        <el-form-item v-file-drop :label="t('活动照片')" required>
          <el-upload v-model:file-list="form.photos" list-type="picture-card"
                     :auto-upload="false" multiple :limit="MAX_FILES"
                     accept="image/png,image/jpeg,image/webp"
                     :on-change="f => onPick(f, 'photos')"
                     :on-exceed="() => onExceed('活动照片')">
            <UploadBox card />
          </el-upload>
          <div class="dim">
            {{ t('本人在活动现场的照片，最多 {0} 张，每张不超过 {1}MB', [MAX_FILES, MAX_MB]) }}
          </div>
        </el-form-item>
        <el-form-item :label="t('备注')">
          <el-input v-model="form.note" maxlength="256" show-word-limit
                    :placeholder="t('选填，供审批人参考的补充说明')" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="form.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="form.busy" @click="submit">{{ t('提交') }}</el-button>
      </template>
    </el-dialog>
  </el-card>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { useCloseGuard } from '../composables/closeGuard'
import { auth } from '../store'
import { loadRules, rules } from '../composables/platformRules'
import { useNarrow } from '../composables/useNarrow'
import DataCards from './DataCards.vue'
import UploadBox from './UploadBox.vue'
import { t } from '../i18n'

const emit = defineEmits(['total'])
const narrow = useNarrow()
// 志愿北京对接部门的实际名称（登录信息里带下来），文案里别写死部门名
const vbDept = computed(() => t(auth.user?.vb_dept_name || '校青协'))
const STATUS_TYPES = { pending: 'warning', approved: 'success',
                       rejected: 'danger', revoked: 'info' }
const MAX_FILES = 3
const MAX_MB = 5

const items = ref([])
// 没拿到结果之前当关闭处理：关闭受理时不该先闪出登记按钮
const enabled = ref(false)
const form = ref(empty())
const proofsItem = ref(null)
const proofInput = () => proofsItem.value?.$el?.querySelector('input[type=file]')

function empty() {
  return { visible: false, title: '', day: '', hours: 2, desc: '',
           note: '', proofs: [], photos: [], busy: false }
}
const openForm = () => { form.value = { ...empty(), visible: true } }
const reset = () => { form.value = empty() }
const guardForm = useCloseGuard(() => ({ ...form.value, visible: 0, busy: 0, proofs: form.value.proofs.length, photos: form.value.photos.length }))

const load = async () => {
  const d = await api.get('/api/me/hours-claims')
  items.value = d.items
  enabled.value = d.enabled
  emit('total', d.counted_total)
}
onMounted(() => { loadRules(); load() })

function onPick(file, which) {
  const raw = file.raw || {}
  const okType = which === 'proofs'
    ? ['image/png', 'image/jpeg', 'image/webp', 'application/pdf'].includes(raw.type)
    : ['image/png', 'image/jpeg', 'image/webp'].includes(raw.type)
  const okSize = (file.size || 0) <= MAX_MB * 1024 * 1024
  if (!okType || !okSize) {
    ElMessage.warning(okType
      ? t('单个文件不得超过 {0}MB', [MAX_MB])
      : t(which === 'proofs' ? '证明材料只支持图片和 PDF' : '活动照片只支持图片'))
    form.value[which] = form.value[which].filter(f => f.uid !== file.uid)
  }
}

function onExceed(what) {
  ElMessage.warning(t('{0}最多 {1} 份', [t(what), MAX_FILES]))
}

// 只登记参加过的活动：今天以后的日子不给选（今天可以）
const isFuture = d => {
  const end = new Date()
  end.setHours(23, 59, 59, 999)
  return d > end
}

async function submit() {
  const f = form.value
  if (f.title.trim().length < 2) return ElMessage.warning(t('请填写活动名称'))
  if (!f.day) return ElMessage.warning(t('请选择活动日期'))
  if (f.desc.trim().length < 20) return ElMessage.warning(t('服务描述不少于 20 字'))
  if (!f.proofs.length) return ElMessage.warning(t('请上传证明材料'))
  if (!f.photos.length) return ElMessage.warning(t('请上传本人活动照片'))
  f.busy = true
  try {
    const body = new FormData()
    body.append('title', f.title.trim())
    body.append('service_date', f.day)
    body.append('hours', String(f.hours))
    body.append('service_desc', f.desc.trim())
    body.append('note', f.note.trim())
    f.proofs.forEach(x => body.append('proofs', x.raw))
    f.photos.forEach(x => body.append('photos', x.raw))
    try {
      await api.post('/api/me/hours-claims', body)
    } catch (e) {
      // 填表期间管理员关了受理：重新拉一次，收起登记入口
      if (e?.status === 403) { f.visible = false; load() }
      throw e
    }
    ElMessage.success(t('已提交，{0} 审批后将通知您', [vbDept.value]))
    f.visible = false
    load()
  } finally { f.busy = false }
}

async function withdraw(row) {
  try {
    await ElMessageBox.confirm(
      t('撤回「{0}」这条登记？证明材料和照片将一并删除，之后可重新登记。', [row.title]),
      t('撤回补登'), { confirmButtonText: t('撤回'), cancelButtonText: t('取消'), type: 'warning' })
  } catch { return }
  await api.post(`/api/me/hours-claims/${row.id}/withdraw`)
  ElMessage.success(t('已撤回'))
  load()
}
</script>
