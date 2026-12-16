<template>
  <div v-loading="loading">
    <div class="toolbar">
      <!-- 码是幂等的，生成过就不必再点；按钮留着只会让人以为还能再生成一套 -->
      <el-button v-if="!data?.tasks?.take" type="primary" @click="ensureTasks">
        <el-icon><Plus /></el-icon>&nbsp;生成领取 / 归还码
      </el-button>
      <el-button v-if="data?.tasks?.take" @click="openQR('take')">领取码</el-button>
      <el-button v-if="data?.tasks?.return" @click="openQR('return')">归还码</el-button>
      <el-button type="primary" plain :disabled="!data?.not_taken"
                 @click="openRemind('take')">
        提醒领取（{{ data?.not_taken || 0 }} 人）
      </el-button>
      <el-button type="warning" plain :disabled="!data?.outstanding"
                 @click="openRemind('return')">
        提醒归还（{{ data?.outstanding || 0 }} 人）
      </el-button>
      <RefreshBar :load="load" :at="loadedAt" />
      <span class="dim">领取与归还各一个码，现场也可手动登记</span>
    </div>

    <!-- 应领 = 已领 + 未领，只算现在岗位统一发放服装的人；
         已归还、未归还算所有领过衣服的人，领了之后退出的也要追回 -->
    <div class="nums" :class="{ narrow }">
      <el-card shadow="never" class="num"><b>{{ data?.expected || 0 }}</b><div class="dim">应领</div></el-card>
      <el-card shadow="never" class="num"><b>{{ data?.received || 0 }}</b><div class="dim">已领</div></el-card>
      <el-card shadow="never" class="num"><b>{{ data?.not_taken || 0 }}</b><div class="dim">未领</div></el-card>
      <el-card shadow="never" class="num"><b>{{ data?.returned || 0 }}</b><div class="dim">已归还</div></el-card>
      <el-card shadow="never" class="num warn">
        <b>{{ data?.outstanding || 0 }}</b><div class="dim">未归还</div>
        <small v-if="data?.outstanding_withdrawn" class="dim">含已退出 {{ data.outstanding_withdrawn }} 人</small>
      </el-card>
    </div>

    <!-- 现场找人：几十上百人的台账，靠翻页找一个名字太慢 -->
    <div class="toolbar">
      <el-input v-model="flt.q" placeholder="搜索姓名、学号或手机号" clearable style="width:200px" />
      <!-- 「全部」那一项是空串：empty-values 去掉空串，让「全部岗位」照常显示出来 -->
      <el-select v-model="flt.position" :empty-values="[null, undefined]" style="width:160px">
        <el-option value="" label="全部岗位" />
        <el-option v-for="p in positions" :key="p" :value="p" :label="p" />
      </el-select>
      <el-select v-model="flt.state" :empty-values="[null, undefined]" style="width:130px">
        <el-option v-for="o in STATE_OPTIONS" :key="o.value" :value="o.value" :label="o.label" />
      </el-select>
    </div>

    <!-- 勾一批再点，一次登记一整个岗位；单个的人就在他那一行上点（见手动登记列） -->
    <div class="toolbar">
      <template v-if="selected.length">
        <span class="dim">已选 {{ selected.length }} 人：</span>
        <el-button type="primary" @click="batch('take')">登记领取</el-button>
        <el-button type="warning" @click="batch('return')">登记归还</el-button>
        <el-button plain @click="batch('cancel_return')">撤销归还</el-button>
        <el-button type="danger" plain @click="batch('cancel_take')">撤销领取</el-button>
      </template>
      <span v-else class="dim">勾选多个人可批量登记；单个人直接在他那一行点</span>
    </div>

    <DataCards v-if="narrow" :rows="rows" title-key="name"
               row-key="student_id" :selectable="true" @selection-change="onSelect"
               :fields="[{ key: 'phone_text', label: '手机号' },
                         { key: 'position_text', label: '岗位' }]"
               empty="暂无需要领取服装的志愿者">
      <template #extra="{ row }">
        <el-tag size="small" :type="tagType(row)">{{ tagText(row) }}</el-tag>
      </template>
      <template #actions="{ row }">
        <AttireOps :row="row" @do="one" />
      </template>
    </DataCards>
    <el-table v-else :data="rows" size="small" max-height="360"
              @selection-change="onSelect">
      <el-table-column type="selection" width="40" />
      <el-table-column prop="name" label="姓名" width="110" />
      <el-table-column prop="phone_text" label="手机号" width="130" />
      <el-table-column prop="position_text" label="岗位" min-width="130" />
      <el-table-column label="状态" width="100">
        <template #default="{ row }">
          <el-tag size="small" :type="tagType(row)">{{ tagText(row) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="领取 / 归还" min-width="170">
        <!-- 代登的那一次在自己的时间下面写一行「由某某代登」，登记错了能找到人 -->
        <template #default="{ row }">
          <span class="att-time dim">
            <span>{{ fmtDT(row.taken_at) || '—' }}</span>
            <small v-if="row.taken_proxy">由{{ row.taken_proxy }}代登</small>
          </span>
          <span class="dim"> / </span>
          <span class="att-time dim">
            <span>{{ fmtDT(row.returned_at) || '—' }}</span>
            <small v-if="row.returned_proxy">由{{ row.returned_proxy }}代登</small>
          </span>
        </template>
      </el-table-column>
      <!-- 现场没网、码贴反了都得有人工兜底，所以按钮就放在人这一行上 -->
      <el-table-column label="手动登记" width="210" fixed="right">
        <template #default="{ row }"><AttireOps :row="row" @do="one" /></template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="rm.visible" :title="rm.action === 'take' ? '提醒领取服装' : '提醒归还服装'"
               width="440"
               :before-close="guardRemind" @opened="guardRemind.snap">
      <p class="dim">
        {{ rm.action === 'take'
           ? '发给该范围内尚未领取服装的志愿者。'
           : '发给该范围内尚未归还服装的志愿者。' }}
      </p>
      <!-- 现场往往是「东门那几个人还没还」或者「通州校区那批」，
           整场群发等于给已经还了的人白推一条。可以不选、可以选几个 -->
      <el-form label-width="72px">
        <el-form-item label="岗位">
          <el-select v-model="rm.shiftIds" multiple collapse-tags
                     collapse-tags-tooltip clearable placeholder="全部岗位"
                     style="width:100%">
            <el-option v-for="g in allShifts" :key="g.id" :value="g.id"
                       :label="`${g.name}（${g.time_text}）`" />
          </el-select>
        </el-form-item>
        <el-form-item label="校区">
          <el-select v-model="rm.campuses" multiple collapse-tags
                     collapse-tags-tooltip clearable placeholder="全部校区"
                     style="width:100%">
            <el-option v-for="c in campuses" :key="c" :value="c" :label="c" />
          </el-select>
        </el-form-item>
        <!-- 现场的事常在提醒里补一句：还到哪间屋、几点之前 -->
        <el-form-item label="备注">
          <el-input v-model="rm.note" maxlength="100" show-word-limit
                    placeholder="选填，将随本条提醒一并发送" />
        </el-form-item>
      </el-form>
      <el-checkbox v-model="rm.needAck">要求志愿者点「我已知悉」</el-checkbox>
      <div class="dim">勾选后可在「签收情况」查看并一键提醒。</div>
      <template #footer>
        <el-button @click="rm.visible = false">取消</el-button>
        <el-button type="primary" :loading="rm.busy" @click="remind">发送</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="qr.visible" :title="'服装' + qr.label + '码'" width="380">
      <div style="text-align:center" v-if="qr.token">
        <!-- 必须带 base：不传的话码里编的是相对路径，相机只会当一行字显示 -->
        <img :src="`/api/attire/qr.svg?token=${qr.token}&base=${qrBase()}&t=${Date.now()}`"
             width="260" height="260" alt="服装二维码" />
        <!-- 不出那串码、也不出链接：能念给群里、能转发的凭据，等于谁都能替别人领。
             要看码只有一条路——把这一屏亮在来领的人面前（同签到二维码那边） -->
        <div>{{ title }}·服装{{ qr.label }}码</div>
        <div class="dim">请将此屏展示在{{ qr.label }}处，避免与其他二维码混淆</div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import { api, fmtDT, qrBase } from '../api'
import { useNarrow } from '../composables/useNarrow'
import { useCloseGuard } from '../composables/closeGuard'
import AttireOps from './AttireOps.vue'
import DataCards from './DataCards.vue'
import RefreshBar from './RefreshBar.vue'

const props = defineProps({
  activityId: { type: String, required: true },
  // 二维码弹窗上要写「活动名·服装领取码」：那一屏是贴在现场的，
  // 光看码分不出是哪场活动的哪个码
  title: { type: String, default: '' },
  // 提醒时能挑场次
  allShifts: { type: Array, default: () => [] },
})
const narrow = useNarrow()
const data = ref(null)
const loading = ref(false)
const selected = ref([])      // 批量登记勾的人
const qr = ref({ visible: false, token: '', label: '' })
const loadedAt = ref(0)
const campuses = ref([])      // 校区清单以后端为准，别在这儿抄第二份

async function load() {
  loading.value = true
  try {
    data.value = await api.get(`/api/staff/activities/${props.activityId}/attire`)
    loadedAt.value = Date.now()
    selected.value = []       // 名单重拉之后，之前勾的那批已经不是同一批人了
  } finally { loading.value = false }
}
const onSelect = rows => { selected.value = rows }
onMounted(async () => {
  await load()
  try {
    campuses.value = (await api.get('/api/auth/constants', { silent: true })).campuses || []
  } catch { /* 拿不到就只按场次筛 */ }
})

// 筛选项与表格里的状态标签同一套叫法：领了还没还的就是「未归还」
const STATE_OPTIONS = [
  { value: '', label: '全部状态' }, { value: 'not_taken', label: '未领取' },
  { value: 'taken', label: '未归还' }, { value: 'returned', label: '已归还' },
]
const flt = ref({ q: '', position: '', state: '' })
const stateOf = r => (r.returned ? 'returned' : r.taken ? 'taken' : 'not_taken')
const positions = computed(() => [...new Set((data.value?.items || [])
  .map(r => r.position).filter(Boolean))].sort((a, b) => a.localeCompare(b, 'zh')))
// 分组顺序与后端一致（未还在前、其中已领在未领前），同一类里姓名按拼音排：
// 库里按编码排的汉字看着像乱序，浏览器的 zh 排序就是拼音序
const RANK = { taken: 0, not_taken: 1, returned: 2 }
const rows = computed(() => {
  const q = flt.value.q.trim().toLowerCase()
  return (data.value?.items || [])
    .filter(r => !q || r.name.toLowerCase().includes(q) || r.student_id.includes(q)
      || (r.phone || '').includes(q))
    .filter(r => !flt.value.position || r.position === flt.value.position)
    .filter(r => !flt.value.state || stateOf(r) === flt.value.state)
    .sort((a, b) => RANK[stateOf(a)] - RANK[stateOf(b)] || a.name.localeCompare(b.name, 'zh'))
    // 领了衣服又退出的人没有岗位，空着一栏会让人以为数据丢了
    .map(r => ({ ...r, position_text: r.withdrawn ? '已退出' : r.position,
                 phone_text: r.phone || '—' }))
})

const tagText = r => (r.returned ? '已归还' : r.taken ? '未归还' : '未领取')
const tagType = r => (r.returned ? 'success' : r.taken ? 'warning' : 'info')

async function ensureTasks() {
  await api.post(`/api/staff/activities/${props.activityId}/attire-tasks`, {})
  ElMessage.success('领取码与归还码已就绪')
  load()
}

function openQR(action) {
  qr.value = { visible: true, token: data.value.tasks[action].token,
               label: action === 'take' ? '领取' : '归还' }
}

/** 勾一批一起登记：现场常常是「这个岗位的十几个人一次领走」。 */
async function batch(action) {
  await api.post(`/api/staff/activities/${props.activityId}/attire/batch`,
    { action, student_ids: selected.value.map(r => r.student_id) })
  ElMessage.success(`已登记 ${selected.value.length} 人`)
  load()
}

async function one(action, row) {
  await api.post(`/api/staff/activities/${props.activityId}/attire/batch`,
    { action, student_ids: [row.student_id] })
  ElMessage.success('已登记')
  load()
}

const rm = ref({ visible: false, action: 'return', shiftIds: [], campuses: [],
                 needAck: false, note: '', busy: false })
const guardRemind = useCloseGuard(() => [rm.value.shiftIds, rm.value.campuses, rm.value.note, rm.value.needAck])
const openRemind = action => {
  rm.value = { visible: true, action, shiftIds: [], campuses: [],
               needAck: false, note: '', busy: false }
}

async function remind() {
  rm.value.busy = true
  try {
    const d = await api.post(`/api/staff/activities/${props.activityId}/attire/remind`,
      { action: rm.value.action, shift_ids: rm.value.shiftIds,
        campuses: rm.value.campuses, need_ack: rm.value.needAck,
        note: rm.value.note })
    ElMessage.success(`已提醒 ${d.count} 位志愿者（${d.scope}）`
      + (d.batch_id ? '，要求签收' : ''))
    rm.value.visible = false
  } finally { rm.value.busy = false }
}
</script>

<style scoped>
/* 五张卡一排；手机上分两排：领取三张一排、归还两张一排 */
.nums { display: grid; grid-template-columns: repeat(5, 1fr); gap: 16px; margin-bottom: 12px; }
.nums.narrow { grid-template-columns: repeat(6, 1fr); gap: 8px; }
.nums.narrow .num { grid-column: span 2; }
.nums.narrow .num:nth-child(n+4) { grid-column: span 3; }
.nums.narrow .num :deep(.el-card__body) { padding: 8px 4px; }
.num { text-align: center; border-radius: 4px; }
.num small { display: block; font-size: 12px; margin-top: 4px; }
.num b { font-size: 26px; color: var(--ruc-red); }
.num.warn b { color: var(--el-color-warning); }
.att-time { display: inline-flex; flex-direction: column; vertical-align: top; }
.att-time small { font-size: 12px; }
</style>
