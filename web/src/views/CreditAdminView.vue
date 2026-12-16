<!-- 学分认定（管理端）：管理员和管理员指定的管理人。
     批次列表 → 选一个批次看名单 → 点一个人处理特殊情况（绑定、加条目、排除条目）。
     管理端不翻译，文字直接写中文。 -->
<template>
  <div class="page page-wide">
    <div class="page-head">
      <h2>学分认定</h2>
      <div class="btn-row">
        <el-button v-if="access.assign_managers" @click="openManagers">管理人</el-button>
        <el-button type="primary" @click="openBatch()">新建批次</el-button>
      </div>
    </div>

    <el-card shadow="never" class="gap">
      <el-table :data="batches" highlight-current-row :current-row-key="current?.id" row-key="id"
                @row-click="selectBatch" empty-text="还没有批次">
        <el-table-column label="批次名称" prop="name" min-width="180" />
        <el-table-column label="开放时段" min-width="220">
          <template #default="{ row }">{{ openSpan(row) }}</template>
        </el-table-column>
        <el-table-column label="认定时间范围" min-width="200">
          <template #default="{ row }">{{ row.range_start }} 至 {{ row.range_end }}</template>
        </el-table-column>
        <el-table-column label="开放人数" prop="listed" width="90" />
        <el-table-column label="已导入人数" width="100">
          <template #default="{ row }">{{ row.imported }}（达标 {{ row.passed }}）</template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="STATUS_TYPE[row.status]" size="small">{{ row.status_label }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="300">
          <template #default="{ row }">
            <div class="btn-row" @click.stop>
              <el-button size="small" link type="primary" @click="openBatch(row)">设置</el-button>
              <el-button v-if="row.status !== 'open'" size="small" link type="primary"
                         @click="toggleOpen(row, 'open')">开放</el-button>
              <el-button v-else size="small" link type="warning"
                         @click="toggleOpen(row, 'close')">结束</el-button>
              <el-button size="small" link @click="copyBatch(row)">复制</el-button>
              <el-button size="small" link @click="exportBatch(row)">导出</el-button>
              <el-button v-if="row.status === 'draft'" size="small" link type="danger"
                         @click="removeBatch(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 选中批次的开放名单 -->
    <el-card v-if="current" shadow="never">
      <template #header>
        <b>{{ current.name }}</b>
        <span class="dim head-note">只有名单里的学号能打开学分认定页面。</span>
      </template>
      <div class="toolbar">
        <el-input v-model="q" clearable placeholder="学号或姓名" style="width:200px"
                  @keyup.enter="loadStudents(1)" @clear="loadStudents(1)" />
        <el-button @click="loadStudents(1)">搜索</el-button>
        <el-button @click="manual.visible = true">手动增删学号</el-button>
        <el-button @click="openPattern">批量添加</el-button>
      </div>
      <el-table :data="students.items" @row-click="openPerson" empty-text="名单里还没有人">
        <el-table-column label="学号" prop="student_id" width="140" />
        <el-table-column label="姓名" width="120">
          <template #default="{ row }">
            <span v-if="row.has_account">{{ row.name }}</span>
            <span v-else class="dim">未登录过平台</span>
          </template>
        </el-table-column>
        <el-table-column label="志愿北京" width="100">
          <template #default="{ row }">{{ row.bound ? '已绑定' : '—' }}</template>
        </el-table-column>
        <el-table-column label="导入时间" width="170">
          <template #default="{ row }">{{ row.imported_at ? fmtDT(row.imported_at) : '—' }}</template>
        </el-table-column>
        <el-table-column label="活动数" prop="counted" width="80" />
        <el-table-column label="总时长" prop="hours" width="80" />
        <el-table-column label="是否达标" width="100">
          <template #default="{ row }">
            <el-tag v-if="row.passed === true" type="success" size="small">达标</el-tag>
            <el-tag v-else-if="row.passed === false" type="warning" size="small">未达标</el-tag>
            <span v-else class="dim">未导入</span>
          </template>
        </el-table-column>
        <el-table-column label="未达标原因" prop="reason" min-width="200" />
      </el-table>
      <Pager :page="students.page" :page-size="students.page_size" :total="students.total"
             @change="loadStudents" />
    </el-card>

    <!-- 新建 / 设置批次 -->
    <el-dialog v-model="bf.visible" :title="bf.id ? '批次设置' : '新建批次'" width="560">
      <el-form label-width="110px">
        <el-form-item label="批次名称" required>
          <el-input v-model="bf.name" maxlength="64" />
        </el-form-item>
        <el-form-item label="认定时间范围" required>
          <el-date-picker v-model="bf.range" type="daterange" value-format="YYYY-MM-DD"
                          start-placeholder="入学日" end-placeholder="离校日" style="width:100%" />
          <div class="dim hint">服务日期落在这个区间内的记录才计入，一般填这一届的入学日到离校日。</div>
        </el-form-item>
        <el-form-item label="开放范围">
          <div class="patterns">
            <div class="btn-row">
              <el-tag v-for="(p, i) in bf.auto_patterns" :key="p" closable
                      @close="bf.auto_patterns.splice(i, 1)">{{ p }}</el-tag>
            </div>
            <div class="btn-row">
              <el-input v-model="bf.patternDraft" placeholder="如 2024******" style="width:180px"
                        @keyup.enter="addAutoPattern" />
              <el-button @click="addAutoPattern">添加</el-button>
            </div>
            <div class="dim hint">范围内的学号自动加入名单：保存时加入平台上已有的同学，之后第一次登录的同学登录时加入。写法同批量添加，一次一条。</div>
          </div>
        </el-form-item>
        <el-form-item label="截止时间">
          <DateTimeField v-model="bf.deadline" placeholder="不填则手动结束" />
        </el-form-item>
        <el-form-item label="认定规则">
          <div class="rules">
            <div><el-checkbox v-model="bf.rules.count_on" />活动数目不少于
              <el-input-number v-model="bf.rules.count" :min="0" size="small" controls-position="right" /> 个</div>
            <div><el-checkbox v-model="bf.rules.hours_on" />总时长不少于
              <el-input-number v-model="bf.rules.hours" :min="0" :step="0.5" size="small" controls-position="right" /> 小时</div>
            <div><el-checkbox v-model="bf.rules.single_on" />单次不少于
              <el-input-number v-model="bf.rules.single_hours" :min="0" :step="0.5" size="small" controls-position="right" /> 小时的活动不少于
              <el-input-number v-model="bf.rules.single_times" :min="0" size="small" controls-position="right" /> 次</div>
            <div class="dim">不启用的规则不参与达标判定。</div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="bf.visible = false">取消</el-button>
        <el-button type="primary" :loading="bf.busy" @click="saveBatch">保存</el-button>
      </template>
    </el-dialog>

    <!-- 手动增删学号 -->
    <el-dialog v-model="manual.visible" title="手动增删学号" width="480">
      <el-input v-model="manual.text" type="textarea" :rows="6" placeholder="一行一个学号" />
      <template #footer>
        <el-button @click="manual.visible = false">取消</el-button>
        <el-button type="danger" plain :loading="manual.busy" @click="saveManual('remove')">移除</el-button>
        <el-button type="primary" :loading="manual.busy" @click="saveManual('add')">添加</el-button>
      </template>
    </el-dialog>

    <!-- 通配批量增删 -->
    <el-dialog v-model="pt.visible" title="批量添加" width="520">
      <p class="dim">按规则批量添加学号，一次一条：<code>*</code> 代表任意一位，其他位要完全相同，位数与学号一致。例如 <code>2024******</code> 是 2024 级全部，<code>****20****</code> 是第 5、6 位为 20 的学号。</p>
      <div class="toolbar">
        <el-radio-group v-model="pt.mode" @change="pt.preview = null">
          <el-radio-button value="add">添加</el-radio-button>
          <el-radio-button value="remove">移除</el-radio-button>
        </el-radio-group>
        <el-input v-model="pt.pattern" style="width:200px" @input="pt.preview = null" />
        <el-button :loading="pt.busy" @click="previewPattern">预览</el-button>
      </div>
      <div v-if="pt.preview" class="preview">
        匹配到 {{ pt.preview.count.toLocaleString() }} 个学号<template v-if="pt.preview.count">，前 {{ pt.preview.sample.length }} 个：{{ pt.preview.sample.join('、') }}</template>
      </div>
      <template #footer>
        <el-button @click="pt.visible = false">取消</el-button>
        <el-button type="primary" :disabled="!pt.preview?.count" :loading="pt.busy"
                   @click="applyPattern">{{ pt.mode === 'remove' ? '移除' : '添加' }}</el-button>
      </template>
    </el-dialog>

    <!-- 个人：绑定、明细、特殊情况 -->
    <el-drawer v-model="ps.visible" :size="narrow ? '100%' : '880px'" :title="personTitle">
      <template v-if="ps.data">
        <div class="section">
          <div class="line">
            <b>志愿北京账号：</b>
            <template v-if="ps.data.binding">
              uid {{ ps.data.binding.bv_uid }}，{{ ps.data.binding.manual ? '手动绑定' : '本人扫码绑定' }}于 {{ fmtDT(ps.data.binding.bound_at) }}
            </template>
            <span v-else class="dim">未绑定</span>
            <span class="btn-row head-note">
              <el-button size="small" @click="bindDlg.visible = true">手动绑定志愿北京账号</el-button>
              <el-button v-if="ps.data.binding" size="small" type="danger" plain @click="unbind">解除绑定</el-button>
            </span>
          </div>
          <div class="line">
            <el-tag v-if="ps.data.verdict.passed" type="success">达标</el-tag>
            <el-tag v-else type="warning">未达标：还差 {{ ps.data.verdict.short }}</el-tag>
            <span class="dim head-note">计入 {{ ps.data.verdict.counted }} 条，共 {{ ps.data.verdict.hours }} 小时；导入 {{ ps.data.import_count }} 次</span>
          </div>
        </div>
        <div class="toolbar">
          <el-button type="primary" @click="openRecord">手动添加一条记录</el-button>
        </div>
        <el-table :data="ps.data.records" empty-text="还没有记录">
          <el-table-column label="活动名称" min-width="200">
            <template #default="{ row }">
              <span v-if="row.activity_name">{{ row.activity_name }}</span>
              <span v-else class="dim">志愿北京未填活动名称</span>
              <el-tag v-if="row.source === 'manual'" size="small" effect="plain" class="tag-gap">手动添加</el-tag>
              <el-tag v-if="row.merge_group" size="small" effect="plain" type="warning" class="tag-gap">合并组 {{ row.merge_group }}</el-tag>
              <div v-if="row.add_reason" class="dim">添加原因：{{ row.add_reason }}</div>
              <div v-if="row.excluded" class="dim">排除原因：{{ row.exclude_reason }}</div>
            </template>
          </el-table-column>
          <el-table-column label="主办组织" prop="org_name" min-width="140" />
          <el-table-column label="服务日期" prop="service_date" width="110" />
          <el-table-column label="时长" prop="hours" width="70" />
          <el-table-column label="备注" prop="notes" min-width="140" show-overflow-tooltip />
          <el-table-column label="是否计入" width="110">
            <template #default="{ row }">
              <el-tag v-if="row.counted" type="success" size="small">计入</el-tag>
              <el-tag v-else type="info" size="small" effect="plain">{{ row.not_counted }}</el-tag>
              <div v-if="row.source === 'bv' && row.bv_state !== '3'" class="dim">状态 {{ row.bv_state || '空' }}</div>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="110">
            <template #default="{ row }">
              <div class="btn-row">
                <el-button v-if="!row.excluded" size="small" link type="warning" @click="exclude(row)">排除</el-button>
                <el-button v-else size="small" link type="primary" @click="include(row)">恢复计入</el-button>
                <el-button v-if="row.source === 'manual'" size="small" link type="danger" @click="removeRecord(row)">删除</el-button>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </template>
    </el-drawer>

    <el-dialog v-model="bindDlg.visible" title="手动绑定志愿北京账号" width="440">
      <el-form label-width="120px">
        <el-form-item label="志愿北京账号 uid" required><el-input v-model="bindDlg.uid" /></el-form-item>
        <el-form-item label="绑定原因" required>
          <el-input v-model="bindDlg.reason" type="textarea" :rows="2" maxlength="500" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="bindDlg.visible = false">取消</el-button>
        <el-button type="primary" @click="bind">绑定</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="rec.visible" title="手动添加一条记录" width="480">
      <el-form label-width="90px">
        <el-form-item label="活动名称" required><el-input v-model="rec.activity_name" maxlength="255" /></el-form-item>
        <el-form-item label="主办组织"><el-input v-model="rec.org_name" maxlength="255" /></el-form-item>
        <el-form-item label="服务日期" required>
          <el-date-picker v-model="rec.service_date" type="date" value-format="YYYY-MM-DD" style="width:100%" />
        </el-form-item>
        <el-form-item label="时长" required>
          <el-input-number v-model="rec.hours" :min="0.5" :step="0.5" /> <span class="dim">小时</span>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="rec.notes" maxlength="500" /></el-form-item>
        <el-form-item label="添加原因" required>
          <el-input v-model="rec.reason" type="textarea" :rows="2" maxlength="500" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="rec.visible = false">取消</el-button>
        <el-button type="primary" @click="saveRecord">添加</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="mg.visible" title="管理人" width="480">
      <p class="dim">这些人可以在学分认定里处理特殊情况。</p>
      <div class="toolbar">
        <el-input v-model="mg.sid" placeholder="学号" style="width:180px" />
        <el-button type="primary" @click="addManager">添加</el-button>
      </div>
      <el-table :data="mg.list" empty-text="还没有管理人">
        <el-table-column label="姓名" prop="name" />
        <el-table-column label="学号" prop="student_id" />
        <el-table-column label="操作" width="80">
          <template #default="{ row }">
            <el-button size="small" link type="danger" @click="removeManager(row)">移除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, download, fmtDT } from '../api'
import { useNarrow } from '../composables/useNarrow'
import DateTimeField from '../components/DateTimeField.vue'
import Pager from '../components/Pager.vue'

const narrow = useNarrow()
const STATUS_TYPE = { draft: 'info', open: 'success', closed: '' }
const access = ref({ manage: false, assign_managers: false })
const batches = ref([])
const current = ref(null)

async function loadBatches() {
  batches.value = await api.get('/api/credit/admin/batches')
  if (current.value) current.value = batches.value.find(b => b.id === current.value.id) || null
}
onMounted(async () => {
  access.value = await api.get('/api/credit/access')
  await loadBatches()
  if (batches.value.length) selectBatch(batches.value[0])
})

function openSpan(b) {
  if (!b.opened_at) return b.deadline ? `未开放，截止 ${fmtDT(b.deadline)}` : '未开放'
  const end = b.closed_at || b.deadline
  return `${fmtDT(b.opened_at)} 至 ${end ? fmtDT(end) : '手动结束'}`
}

// —— 批次 ——
const blank = () => ({ visible: true, busy: false, id: '', name: '', range: [], deadline: '',
  auto_patterns: [], patternDraft: '',
  rules: { count_on: false, count: 0, hours_on: false, hours: 0,
           single_on: false, single_hours: 0, single_times: 0 } })
const bf = ref({ ...blank(), visible: false })

function openBatch(row) {
  const f = blank()
  if (row) {
    const r = row.rules
    Object.assign(f, { id: row.id, name: row.name, range: [row.range_start, row.range_end],
      auto_patterns: [...(row.auto_patterns || [])],
      deadline: row.deadline ? new Date(row.deadline) : '',
      rules: { count_on: r.count.on, count: r.count.value, hours_on: r.hours.on,
               hours: r.hours.value, single_on: r.single.on,
               single_hours: r.single.hours, single_times: r.single.times } })
  }
  bf.value = f
}

function localISO(d) {
  if (!d) return ''
  const x = d instanceof Date ? d : new Date(d)
  const p = n => String(n).padStart(2, '0')
  return `${x.getFullYear()}-${p(x.getMonth() + 1)}-${p(x.getDate())}T${p(x.getHours())}:${p(x.getMinutes())}:00`
}

function addAutoPattern() {
  const p = bf.value.patternDraft.trim()
  if (!p) return
  if (!/^[0-9A-Za-z*]+$/.test(p) || /^\*+$/.test(p)) {
    return ElMessage.warning('写法不对：只能用数字、字母和 *，* 代表任意一位')
  }
  if (!bf.value.auto_patterns.includes(p)) bf.value.auto_patterns.push(p)
  bf.value.patternDraft = ''
}

async function saveBatch() {
  const f = bf.value
  if (!f.name.trim() || f.range?.length !== 2) return ElMessage.warning('请填写批次名称和认定时间范围')
  f.busy = true
  try {
    const body = { name: f.name, range_start: f.range[0], range_end: f.range[1],
                   deadline: localISO(f.deadline), rules: f.rules,
                   auto_patterns: f.auto_patterns }
    const b = f.id ? await api.put(`/api/credit/admin/batches/${f.id}`, body)
      : await api.post('/api/credit/admin/batches', body)
    f.visible = false
    await loadBatches()
    selectBatch(batches.value.find(x => x.id === b.id) || b)
  } finally { f.busy = false }
}

async function toggleOpen(row, action) {
  if (action === 'close') {
    try { await ElMessageBox.confirm(`结束「${row.name}」后学生不能再导入。`, '结束批次', { type: 'warning' }) } catch { return }
  }
  await api.post(`/api/credit/admin/batches/${row.id}/${action}`)
  ElMessage.success(action === 'open' ? '已开放' : '已结束')
  loadBatches()
}

async function copyBatch(row) {
  const b = await api.post(`/api/credit/admin/batches/${row.id}/copy`)
  ElMessage.success('复制规则和认定时间范围，名单和导入记录不复制。')
  await loadBatches()
  openBatch(batches.value.find(x => x.id === b.id) || b)
}

async function removeBatch(row) {
  try { await ElMessageBox.confirm(`删除「${row.name}」？`, '删除批次', { type: 'warning' }) } catch { return }
  await api.del(`/api/credit/admin/batches/${row.id}`)
  if (current.value?.id === row.id) current.value = null
  loadBatches()
}

function exportBatch(row) {
  download(`/api/credit/admin/batches/${row.id}/export`)
}

// —— 名单 ——
const q = ref('')
const students = ref({ items: [], total: 0, page: 1, page_size: 50 })

function selectBatch(row) {
  current.value = row
  q.value = ''
  loadStudents(1)
}

async function loadStudents(page = 1) {
  if (!current.value) return
  const qs = new URLSearchParams({ q: q.value.trim(), page: String(page) })
  students.value = await api.get(`/api/credit/admin/batches/${current.value.id}/students?${qs}`)
}

const manual = ref({ visible: false, text: '', busy: false })
async function saveManual(mode) {
  const ids = manual.value.text.split(/[\s,，、]+/).map(s => s.trim()).filter(Boolean)
  if (!ids.length) return ElMessage.warning('请填写学号')
  manual.value.busy = true
  try {
    const url = `/api/credit/admin/batches/${current.value.id}/students${mode === 'remove' ? '/remove' : ''}`
    const d = await api.post(url, { student_ids: ids })
    ElMessage.success(`${mode === 'remove' ? '移除' : '添加'} ${d.changed} 人`)
    manual.value = { visible: false, text: '', busy: false }
    loadBatches()
    loadStudents(1)
  } finally { manual.value.busy = false }
}

const pt = ref({ visible: false, mode: 'add', pattern: '', preview: null, busy: false })
function openPattern() { pt.value = { visible: true, mode: 'add', pattern: '', preview: null, busy: false } }
async function previewPattern() {
  pt.value.busy = true
  try {
    pt.value.preview = await api.post(`/api/credit/admin/batches/${current.value.id}/students/preview`,
                                      { pattern: pt.value.pattern, mode: pt.value.mode })
  } finally { pt.value.busy = false }
}
async function applyPattern() {
  pt.value.busy = true
  try {
    const d = await api.post(`/api/credit/admin/batches/${current.value.id}/students/pattern`,
                             { pattern: pt.value.pattern, mode: pt.value.mode })
    ElMessage.success(`${pt.value.mode === 'remove' ? '移除' : '添加'} ${d.changed} 人`)
    pt.value.visible = false
    loadBatches()
    loadStudents(1)
  } finally { pt.value.busy = false }
}

// —— 个人 ——
const ps = ref({ visible: false, sid: '', data: null })
const personTitle = computed(() => {
  const u = ps.value.data?.user
  return u ? `${u.name}（${u.student_id}）${u.no_mainland_id ? ' · 无内地身份证' : ''}` : ''
})
async function openPerson(row) {
  if (!row.has_account) return ElMessage.info('这个学号还没登录过平台')
  ps.value = { visible: true, sid: row.student_id, data: null }
  ps.value.data = await api.get(`/api/credit/admin/batches/${current.value.id}/people/${row.student_id}`)
}
async function refreshPerson(d) {
  if (d) ps.value.data = d
  else ps.value.data = await api.get(`/api/credit/admin/batches/${current.value.id}/people/${ps.value.sid}`)
  loadStudents(students.value.page)
  loadBatches()
}

async function askReason(title, label) {
  try {
    const { value } = await ElMessageBox.prompt(label, title, {
      inputType: 'textarea', inputValidator: v => !!v?.trim() || '必填' })
    return value.trim()
  } catch { return '' }
}

async function exclude(row) {
  const reason = await askReason('排除记录', '排除原因（必填）。排除后不计入达标判定，留痕可查。')
  if (!reason) return
  refreshPerson(await api.post(`/api/credit/admin/records/${row.id}/exclude`, { reason }))
}
async function include(row) {
  refreshPerson(await api.post(`/api/credit/admin/records/${row.id}/include`))
}
async function removeRecord(row) {
  try { await ElMessageBox.confirm(`删除手动添加的「${row.activity_name}」？`, '删除记录', { type: 'warning' }) } catch { return }
  refreshPerson(await api.del(`/api/credit/admin/records/${row.id}`))
}

const rec = ref({ visible: false })
function openRecord() {
  rec.value = { visible: true, activity_name: '', org_name: '', service_date: '', hours: 1, notes: '', reason: '' }
}
async function saveRecord() {
  const r = rec.value
  if (!r.activity_name.trim() || !r.service_date || !r.reason.trim()) return ElMessage.warning('请填写活动名称、服务日期和添加原因')
  const { visible, ...body } = r
  refreshPerson(await api.post(
    `/api/credit/admin/batches/${current.value.id}/people/${ps.value.sid}/records`, body))
  rec.value.visible = false
}

const bindDlg = ref({ visible: false, uid: '', reason: '' })
async function bind() {
  const b = bindDlg.value
  if (!b.uid.trim() || !b.reason.trim()) return ElMessage.warning('请填写志愿北京账号 uid 和绑定原因')
  await api.put(`/api/credit/admin/bindings/${ps.value.sid}`, { bv_uid: b.uid.trim(), reason: b.reason })
  bindDlg.value = { visible: false, uid: '', reason: '' }
  refreshPerson()
}
async function unbind() {
  try { await ElMessageBox.confirm('解除后本人下次扫码会重新比对，已导入的明细不变。', '解除绑定', { type: 'warning' }) } catch { return }
  await api.del(`/api/credit/admin/bindings/${ps.value.sid}`)
  refreshPerson()
}

// —— 管理人 ——
const mg = ref({ visible: false, sid: '', list: [] })
async function openManagers() {
  mg.value = { visible: true, sid: '', list: await api.get('/api/credit/admin/managers') }
}
async function addManager() {
  if (!mg.value.sid.trim()) return
  await api.post('/api/credit/admin/managers', { student_id: mg.value.sid.trim() })
  mg.value.sid = ''
  mg.value.list = await api.get('/api/credit/admin/managers')
}
async function removeManager(row) {
  await api.del(`/api/credit/admin/managers/${row.user_id}`)
  mg.value.list = await api.get('/api/credit/admin/managers')
}
</script>

<style scoped>
.gap { margin-bottom: 16px; }
.head-note { margin-left: 8px; }
.toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.hint { line-height: 1.5; margin-top: 4px; }
.patterns { display: flex; flex-direction: column; gap: 8px; width: 100%; }
.rules { display: flex; flex-direction: column; gap: 8px; }
.rules .el-checkbox { margin-right: 8px; }
.preview { margin-top: 12px; line-height: 1.6; word-break: break-all; }
.section { margin-bottom: 16px; }
.line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 8px; }
.tag-gap { margin-left: 4px; }
</style>
