<!-- 平台设置：只有管理员能进。业务规则的可调参数按组分页签，最后是平台公告、账号转接和存储与备份。
     参数的名称、单位、可填范围都由后端给（/api/staff/settings），这里不抄第二份。 -->
<template>
  <div class="page page-wide">
    <h2>平台设置</h2>
    <el-tabs v-model="tab">
      <el-tab-pane v-for="g in groups" :key="g" :label="g" :name="g" />
      <el-tab-pane label="平台公告" name="announcement" />
      <el-tab-pane label="账号转接" name="transfer" />
      <el-tab-pane label="存储与备份" name="storage" />
    </el-tabs>
    <AnnouncementPanel v-if="tab === 'announcement'" />
    <TransferAdminPanel v-else-if="tab === 'transfer'" />
    <StoragePanel v-else-if="tab === 'storage'" />
    <el-card v-else shadow="never" v-loading="loading">
      <p class="dim page-note">
        保存后立即生效，全平台稍后按新值执行；修改记入操作日志。
        <template v-if="tab === '提示分'">提示分每次查看时按全部记录重算，改了分值，所有人的历史分会一起按新分值计算。</template>
      </p>
      <el-form label-position="top" class="set-form">
        <el-form-item v-for="it in shown" :key="it.key">
          <template #label>
            <span>{{ it.label }}</span>
            <el-tag v-if="form[it.key] !== it.default" size="small" type="warning" effect="plain" class="tag">已改</el-tag>
          </template>
          <div v-if="it.kind === 'switch'" class="set-row">
            <el-switch v-model="form[it.key]" :active-value="1" :inactive-value="0"
                       active-text="开启" inactive-text="关闭" />
            <span class="dim">默认{{ it.default ? '开启' : '关闭' }}</span>
            <el-button v-if="form[it.key] !== it.default" link type="primary" size="small"
                       @click="form[it.key] = it.default">恢复默认</el-button>
          </div>
          <div v-else class="set-row">
            <el-input-number v-model="form[it.key]" :min="it.min" :max="it.max" :step="1"
                             step-strictly controls-position="right" />
            <span>{{ it.unit }}</span>
            <span class="dim">范围 {{ it.min }}～{{ it.max }}，默认 {{ it.default }}</span>
            <el-button v-if="form[it.key] !== it.default" link type="primary" size="small"
                       @click="form[it.key] = it.default">恢复默认</el-button>
          </div>
          <div v-if="it.help" class="dim help">{{ it.help }}</div>
          <div v-if="it.updated_at" class="dim help">
            {{ it.updated_by_name || '管理员' }} 修改于 {{ fmtDT(it.updated_at) }}
          </div>
        </el-form-item>
      </el-form>
      <div class="foot">
        <el-button :disabled="!dirty.length" @click="fill(items)">撤销修改</el-button>
        <el-button type="primary" :loading="saving" :disabled="!dirty.length" @click="save">
          保存{{ dirty.length ? `（${dirty.length} 项）` : '' }}
        </el-button>
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api, fmtDT } from '../api'
import AnnouncementPanel from '../components/AnnouncementPanel.vue'
import TransferAdminPanel from '../components/TransferAdminPanel.vue'
import StoragePanel from '../components/StoragePanel.vue'

const route = useRoute()
const loading = ref(false)
const saving = ref(false)
const groups = ref([])
const items = ref([])
const form = ref({})
// 通知点开会带上页签：公告、存储与备份（磁盘与备份告警）
const QUERY_TABS = ['announcement', 'storage']
const tab = ref(QUERY_TABS.includes(route.query.tab) ? route.query.tab : '')

const shown = computed(() => items.value.filter(it => it.group === tab.value))
// 改过、还没保存的项，几个页签的一起算：保存时一起提交
const dirty = computed(() => items.value.filter(({ key, value }) => form.value[key] !== value))

function fill(list) {
  items.value = list
  form.value = Object.fromEntries(list.map(({ key, value }) => [key, value]))
}

async function load() {
  loading.value = true
  try {
    const d = await api.get('/api/staff/settings')
    groups.value = d.groups
    fill(d.items)
    if (!tab.value) tab.value = d.groups[0]
  } finally { loading.value = false }
}

async function save() {
  saving.value = true
  try {
    const values = Object.fromEntries(dirty.value.map(({ key }) => [key, form.value[key]]))
    const d = await api.put('/api/staff/settings', { values })
    fill(d.items)
    ElMessage.success('已保存，几秒内全平台生效')
  } finally { saving.value = false }
}

watch(() => route.query.tab, v => { if (QUERY_TABS.includes(v)) tab.value = v })
onMounted(load)
</script>

<style scoped>
.set-form { max-width: 720px; }
.set-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.help { font-size: 12px; line-height: 1.6; margin-top: 4px; width: 100%; }
.tag { margin-left: 8px; }
.foot { display: flex; justify-content: flex-end; gap: 8px; flex-wrap: wrap; }
</style>
