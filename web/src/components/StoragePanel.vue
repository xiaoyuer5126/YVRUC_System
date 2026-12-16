<!-- 平台设置「存储与备份」：服务器磁盘与各卷占用、备份记录。只能看，备份和恢复在服务器上做。
     备份记录是备份程序每次备完写给后端的一份状态（见 backend/storage.py）。 -->
<template>
  <div v-loading="loading">
    <p class="dim page-note">
      数字在打开页签时读取。备份由服务器上的备份程序每天 {{ data?.backup?.schedule || '03:00' }}
      自动进行，这里只能查看，备份和恢复仍在服务器上操作。
    </p>

    <el-card shadow="never" class="block">
      <template #header><b>服务器磁盘</b></template>
      <el-alert v-if="data?.disk?.low" type="error" :closable="false" show-icon class="alert"
                title="磁盘剩余不足 1 GB：操作日志已暂停记录，活动资料库已暂停上传。请尽快清理磁盘。" />
      <div v-if="data?.disk" class="stats">
        <div class="stat"><div class="dim">总容量</div><b>{{ size(data.disk.total) }}</b></div>
        <div class="stat"><div class="dim">已用</div><b>{{ size(data.disk.used) }}</b></div>
        <div class="stat">
          <div class="dim">剩余</div>
          <b :class="{ bad: data.disk.low }">{{ size(data.disk.free) }}</b>
        </div>
      </div>
      <el-progress v-if="data?.disk" :percentage="usedPct" :show-text="false" :stroke-width="8"
                   :color="data.disk.low ? '#f56c6c' : '#ae0b2a'" class="bar" />
      <div class="parts">
        <div v-for="p in data?.parts || []" :key="p.key" class="part">
          <span>{{ p.label }}</span><span class="dim">{{ size(p.bytes) }}</span>
        </div>
      </div>
    </el-card>

    <el-card shadow="never" class="block">
      <template #header><b>备份</b></template>
      <template v-if="bk">
        <div v-if="bk.last_daily" class="status-line">
          <template v-if="bk.last_daily.ok">
            <el-tag type="success" size="small">成功</el-tag>
            <span>最近一次每日备份：成功，{{ shortDT(bk.last_daily.at) }}，用时 {{ minutes(bk.last_daily.seconds) }} 分钟</span>
          </template>
          <template v-else>
            <el-tag type="danger" size="small">失败</el-tag>
            <span>最近一次每日备份：失败，{{ shortDT(bk.last_daily.at) }}，原因：{{ bk.last_daily.error || '未知' }}</span>
          </template>
        </div>
        <el-alert v-if="bk.stale" type="warning" :closable="false" show-icon class="alert"
                  title="已超过一天没有新的每日备份，请检查服务器上的备份程序是否在运行。" />
        <div v-if="bk.disk_free != null" class="dim line">备份所在磁盘剩余 {{ size(bk.disk_free) }}</div>

        <DataCards v-if="narrow" :rows="rows" title-key="name" row-key="name"
                   :fields="[{ key: 'time', label: '时间' }, { key: 'kindText', label: '种类' },
                             { key: 'sizeText', label: '大小' }, { key: 'dbText', label: '含数据库' }]"
                   empty="暂无备份" />
        <el-table v-else :data="rows" size="small" max-height="420" empty-text="暂无备份">
          <el-table-column prop="name" label="名称" min-width="200" />
          <el-table-column prop="time" label="时间" width="150" />
          <el-table-column prop="kindText" label="种类" width="90" />
          <el-table-column prop="sizeText" label="大小" width="110" />
          <el-table-column prop="dbText" label="含数据库" width="90" />
        </el-table>
        <div v-if="bk.library" class="dim line">
          活动资料库不随每份备份打包，只保留最近一份，同步于 {{ shortDT(bk.library.synced_at) }}，共 {{ size(bk.library.bytes) }}。
        </div>
      </template>
      <div v-else-if="data" class="dim">
        还没有收到备份程序的记录。备份程序完成第一次备份后显示在这里。
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { useNarrow } from '../composables/useNarrow'
import DataCards from './DataCards.vue'

const narrow = useNarrow()
const loading = ref(false)
const data = ref(null)
const bk = computed(() => data.value?.backup || null)

const KIND = { daily: '每日', manual: '手动' }
const rows = computed(() => (bk.value?.items || []).map(b => ({
  ...b, time: shortDT(b.created_at), kindText: KIND[b.kind] || b.kind,
  sizeText: size(b.bytes), dbText: b.database ? '是' : '否' })))

const usedPct = computed(() => {
  const d = data.value?.disk
  return d && d.total ? Math.min(100, Math.round(d.used / d.total * 100)) : 0
})

function size(n) {
  if (n == null) return '—'
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB`
  return `${Math.max(0, Math.round(n / 1024))} KB`
}
/** 本地时间串 → 「12-16 03:00」 */
function shortDT(s) {
  const m = /^\d{4}-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(s || '')
  return m ? `${m[1]}-${m[2]} ${m[3]}:${m[4]}` : '—'
}
function minutes(sec) { return Math.max(1, Math.round((sec || 0) / 60)) }

async function load() {
  loading.value = true
  try { data.value = await api.get('/api/staff/storage') } finally { loading.value = false }
}
onMounted(load)
</script>

<style scoped>
.block { margin-bottom: 16px; }
.alert { margin-bottom: 12px; }
.stats { display: flex; gap: 24px; flex-wrap: wrap; }
.stat b { font-size: 20px; }
.stat b.bad { color: #f56c6c; }
.bar { margin: 12px 0; }
.parts { display: flex; flex-direction: column; gap: 4px; max-width: 360px; }
.part { display: flex; justify-content: space-between; gap: 16px; }
.status-line { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.line { margin: 8px 0; }
</style>
