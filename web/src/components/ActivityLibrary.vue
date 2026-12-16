<!-- 活动资料库：管理端「活动资料」页签和志愿者的「活动资料」弹窗共用这一个。
     网盘式：面包屑、文件夹、列表/宫格、搜索、上传、多选批量操作、在线预览。
     规则（谁能看、谁能传、上限）全在后端（backend/library.py），这里只照接口给的显示。
     页面文字按《活动资料库文案审阅清单》第 8 版定稿。 -->
<template>
  <div class="lib" :class="{ narrow }" v-loading="loading && !data">
    <template v-if="data">
      <div class="lib-head">
        <template v-if="staff && !narrow">
          <span class="lib-title">{{ t('活动资料') }}</span>
          <span class="dim">{{ data.activity.title }}</span>
        </template>
        <span v-else-if="!narrow" class="dim">{{ t('培训材料、活动照片等') }}</span>
        <span v-else class="dim">{{ data.activity.title }}</span>
        <span class="sp" />
        <span v-if="staff" class="quota">
          {{ t('已用 {0} / 1GB', [sizeText(data.used)]) }}
          <el-progress :percentage="usedPercent" :show-text="false" :stroke-width="6"
                       class="quota-bar" />
        </span>
        <span v-else class="quota">{{ t('我上传的 {0}/10', [data.upload.count]) }}</span>
      </div>

      <el-card shadow="never" class="lib-card" body-class="lib-card-body">
        <!-- 工具栏 -->
        <div class="lib-bar">
          <template v-if="!narrow">
            <el-button type="primary" size="small" :disabled="!canUpload" @click="openUpload">
              {{ t('上传') }}
            </el-button>
            <template v-if="staff">
              <el-button size="small" @click="openNewFolder">{{ t('新建文件夹') }}</el-button>
              <el-button size="small" @click="openLink">{{ t('添加链接') }}</el-button>
              <el-button size="small" @click="openSettings">{{ t('志愿者上传设置') }}</el-button>
            </template>
            <span class="sp" />
            <el-select v-if="staff" v-model="uploader" size="small" class="up-filter"
                       @change="clearSel">
              <el-option :label="t('全部上传人')" value="" />
              <el-option :label="t('管理者上传的')" value="__staff" />
              <el-option v-for="u in uploaders" :key="u.id" :label="`${u.name}（${u.n}）`"
                         :value="u.id" />
            </el-select>
            <el-input v-model="q" size="small" clearable :placeholder="t('搜索文件名')"
                      class="search" @input="clearSel" />
            <el-radio-group v-model="view" size="small">
              <el-radio-button value="list">{{ t('列表') }}</el-radio-button>
              <el-radio-button value="grid">{{ t('宫格') }}</el-radio-button>
            </el-radio-group>
          </template>
          <template v-else>
            <el-input v-model="q" clearable :placeholder="t('搜索文件名')" class="search-m"
                      @input="clearSel" />
            <el-select v-if="staff" v-model="uploader" class="up-filter-m" @change="clearSel">
              <el-option :label="t('全部上传人')" value="" />
              <el-option :label="t('管理者上传的')" value="__staff" />
              <el-option v-for="u in uploaders" :key="u.id" :label="`${u.name}（${u.n}）`"
                         :value="u.id" />
            </el-select>
            <el-button @click="toggleSelMode">{{ selMode ? t('取消选择') : t('多选') }}</el-button>
          </template>
        </div>
        <div v-if="staff && narrow" class="lib-bar lib-bar-2">
          <el-button @click="openNewFolder">{{ t('新建文件夹') }}</el-button>
          <el-button @click="openSettings">{{ t('志愿者上传设置') }}</el-button>
        </div>

        <!-- 提示条 -->
        <div v-if="data.disk_low" class="notice warn">{{ t(DISK_LOW) }}</div>
        <div v-if="staff" class="notice">
          {{ data.upload.on ? t('志愿者上传已开启：{0}。', [uploadRangeText]) : t('志愿者上传未开启，仅管理者可上传文件。') }}
        </div>
        <div v-else class="notice" :class="{ warn: !!data.upload.reason }">
          {{ data.upload.reason ? t(data.upload.reason) : t('您可以上传活动照片等文件，每份不得超过 10MB，最多 10 份。上传的文件默认仅管理者和您可见。') }}
        </div>

        <!-- 面包屑 -->
        <div class="crumb">
          <template v-if="filtering">
            <a @click="resetFilter">{{ t('全部文件') }}</a>
            <span> ／ </span><b>{{ filterLabel }}</b>
          </template>
          <template v-else>
            <a v-if="path.length" @click="go(-1)">{{ t('全部文件') }}</a>
            <b v-else>{{ t('全部文件') }}</b>
            <span v-for="(f, i) in pathFolders" :key="f.id">
              <span> ／ </span>
              <b v-if="i === path.length - 1">{{ folderName(f) }}</b>
              <a v-else @click="go(i)">{{ folderName(f) }}</a>
            </span>
          </template>
        </div>

        <!-- 批量操作（电脑） -->
        <div v-if="!narrow && selected.length" class="batch">
          <span>{{ t('已选 {0} 项', [selected.length]) }}</span>
          <el-button size="small" @click="downloadMany(selected)">
            {{ canZip && selected.length > 1 ? t('打包下载') : t('下载') }}
          </el-button>
          <el-button v-if="staff" size="small" @click="openVis(selected)">{{ t('修改可见范围') }}</el-button>
          <el-button size="small" type="danger" plain @click="askDelete(selected)">{{ t('删除') }}</el-button>
          <span class="sp" />
          <el-button size="small" link type="primary" @click="clearSel">{{ t('取消选择') }}</el-button>
        </div>

        <!-- 主体 -->
        <div v-if="!items.folders.length && !items.files.length" class="empty">
          <el-empty :image-size="72" :description="emptyText" />
        </div>
        <!-- 手机：一行一个 -->
        <div v-else-if="narrow" class="mlist">
          <div v-for="f in items.folders" :key="f.id" class="mrow" @click="enter(f)">
            <span class="ico folder">▤</span>
            <div class="info">
              <div class="nm">{{ folderName(f) }}
                <el-tag v-if="f.system" size="small" type="danger" effect="plain">{{ t('默认') }}</el-tag>
              </div>
              <div class="dim">{{ t('{0} 个文件', [folderCount(f.id)]) }}</div>
            </div>
            <span class="dim">›</span>
          </div>
          <div v-for="f in items.files" :key="f.id" class="mrow" :class="{ sel: isSel(f) }"
               @click="selMode ? toggle(f) : preview(f)">
            <el-checkbox v-if="selMode" :model-value="isSel(f)" @click.stop
                         @change="toggle(f)" />
            <span class="ico" :class="kindOf(f)">{{ KIND_LABEL[kindOf(f)] }}</span>
            <div class="info">
              <div class="nm">{{ f.title }}</div>
              <div class="tagline"><el-tag size="small" :type="visTag(f).type" effect="plain">{{ visTag(f).text }}</el-tag></div>
              <div class="dim">{{ uploaderText(f) }} · {{ sizeOrLink(f) }} · {{ timeText(f.created_at) }}</div>
            </div>
            <el-dropdown v-if="!selMode" trigger="click" @command="c => rowCommand(c, f)" @click.stop>
              <el-button link class="more" @click.stop>⋯</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item command="download">{{ t('下载') }}</el-dropdown-item>
                  <el-dropdown-item v-if="staff" command="vis">{{ t('修改可见范围') }}</el-dropdown-item>
                  <el-dropdown-item v-if="canDelete(f)" command="delete">{{ t('删除') }}</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </div>
        </div>
        <!-- 电脑：列表 -->
        <el-table v-else-if="view === 'list'" ref="tableRef" :data="tableRows" row-key="key"
                  class="ltable" @selection-change="onSelChange">
          <el-table-column type="selection" width="40" :selectable="r => r.type === 'file'" />
          <el-table-column :label="t('名称')" min-width="260">
            <template #default="{ row }">
              <div v-if="row.type === 'folder'" class="fname" @click="enter(row.f)">
                <span class="ico folder">▤</span><span class="nm">{{ folderName(row.f) }}</span>
                <el-tooltip v-if="row.f.system" :content="t('默认文件夹，不可删除或重命名')">
                  <el-tag size="small" type="danger" effect="plain">{{ t('默认') }}</el-tag>
                </el-tooltip>
              </div>
              <div v-else class="fname" @click="preview(row.f)">
                <span class="ico" :class="kindOf(row.f)">{{ KIND_LABEL[kindOf(row.f)] }}</span>
                <span class="nm">{{ row.f.title }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column :label="t('可见范围')" min-width="150">
            <template #default="{ row }">
              <el-tooltip v-if="row.type === 'file'" :content="visTag(row.f).full"
                          :disabled="!visTag(row.f).full">
                <el-tag size="small" :type="visTag(row.f).type" effect="plain">{{ visTag(row.f).text }}</el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column :label="t('上传人')" min-width="110">
            <template #default="{ row }">
              <template v-if="row.type === 'file'">
                <template v-if="row.f.uploader">
                  {{ row.f.uploader.name }}
                  <div v-if="row.f.uploader.student_id" class="dim">{{ row.f.uploader.student_id }}</div>
                </template>
                <span v-else class="dim">{{ t('管理者') }}</span>
              </template>
            </template>
          </el-table-column>
          <el-table-column :label="t('大小')" width="100">
            <template #default="{ row }">
              <span class="dim">{{ row.type === 'folder' ? t('{0} 个文件', [folderCount(row.f.id)]) : sizeOrLink(row.f) }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('上传时间')" width="110">
            <template #default="{ row }">
              <span v-if="row.type === 'file'" class="dim">{{ timeText(row.f.created_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('操作')" width="220">
            <template #default="{ row }">
              <template v-if="row.type === 'folder'">
                <template v-if="staff && !row.f.system">
                  <el-button link type="primary" size="small" @click="openRename(row.f)">{{ t('重命名') }}</el-button>
                  <el-button link type="danger" size="small" @click="askDeleteFolder(row.f)">{{ t('删除') }}</el-button>
                </template>
              </template>
              <template v-else>
                <el-button link type="primary" size="small" @click="downloadOne(row.f)">{{ t('下载') }}</el-button>
                <el-button v-if="staff" link type="primary" size="small" @click="openVis([row.f])">{{ t('修改可见范围') }}</el-button>
                <el-button v-if="canDelete(row.f)" link type="danger" size="small" @click="askDelete([row.f])">{{ t('删除') }}</el-button>
              </template>
            </template>
          </el-table-column>
        </el-table>
        <!-- 电脑：宫格 -->
        <div v-else class="grid">
          <div v-for="f in items.folders" :key="f.id" class="gi" @click="enter(f)">
            <div class="thumb folder">▤</div>
            <div class="nm">{{ folderName(f) }}</div>
            <div class="dim">{{ t('{0} 个文件', [folderCount(f.id)]) }}</div>
          </div>
          <div v-for="f in items.files" :key="f.id" class="gi" :class="{ sel: isSel(f) }"
               @click="preview(f)">
            <el-checkbox class="cb" :model-value="isSel(f)" @click.stop @change="toggle(f)" />
            <LibraryThumb v-if="f.thumb" :src="`/api/library/${f.id}/thumb`" class="thumb" />
            <div v-else class="thumb" :class="kindOf(f)">{{ KIND_LABEL[kindOf(f)] }}</div>
            <div class="nm" :title="f.title">{{ f.title }}</div>
            <div class="tagline"><el-tag size="small" :type="visTag(f).type" effect="plain">{{ visTag(f).text }}</el-tag></div>
            <div class="dim">{{ uploaderText(f) }} · {{ sizeOrLink(f) }}</div>
            <div class="dim">{{ timeText(f.created_at) }}</div>
          </div>
        </div>
      </el-card>

      <!-- 手机：上传按钮、多选后的操作条 -->
      <div v-if="narrow && selMode && selected.length" class="mbatch">
        <el-button @click="downloadMany(selected)">
          {{ canZip && selected.length > 1 ? t('打包下载') : t('下载') }}
        </el-button>
        <el-button v-if="staff" @click="openVis(selected)">{{ t('修改可见范围') }}</el-button>
        <el-button type="danger" plain @click="askDelete(selected)">{{ t('删除') }}（{{ selected.length }}）</el-button>
      </div>
      <el-button v-else-if="narrow && canUpload" type="primary" circle class="fab"
                 :title="t('上传')" @click="openUpload">＋</el-button>
    </template>

    <!-- 上传 -->
    <el-dialog v-model="up.visible" :title="t('上传文件')" :width="dialogWidth('520px')"
               append-to-body :close-on-click-modal="!up.busy">
      <div v-file-drop="{ onFiles: addPicked, disabled: up.busy }">
        <el-button v-if="narrow" class="pick-m" @click="pickRef?.click()">{{ t('选择文件') }}</el-button>
        <div v-else class="drop" @click="pickRef?.click()">
          {{ t('将文件拖至此处，或') }}<b>{{ t('点击选择') }}</b>
        </div>
        <input ref="pickRef" type="file" multiple class="hidden-input" @change="onPick">
      </div>
      <div class="tip">{{ t('可一次选择多个文件') }}</div>
      <div v-for="(p, i) in up.files" :key="i" class="picked">
        <span class="nm">{{ p.name }}</span>
        <span class="dim">{{ sizeText(p.size) }}</span>
        <span v-if="tooBig(p)" class="bad">{{ t('「{0}」超过 10MB，未上传', [p.name]) }}</span>
        <el-button link type="danger" size="small" :disabled="up.busy"
                   @click="up.files.splice(i, 1)">✕</el-button>
      </div>
      <template v-if="staff">
        <el-form label-position="top" class="up-form">
          <el-form-item :label="t('上传至')">
            <el-select v-model="up.folder" style="width:100%">
              <el-option :label="t('全部文件')" value="" />
              <el-option v-for="f in data.folders" :key="f.id" :label="folderPath(f)" :value="f.id" />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('可见范围')">
            <VisRadios v-model:vis="up.vis" v-model:posts="up.posts" :options="data.posts"
                       :private-label="t('仅管理者')" />
          </el-form-item>
        </el-form>
        <el-checkbox v-model="up.notify" :disabled="up.vis === 'admin'">{{ t('通知能看到的人') }}</el-checkbox>
      </template>
      <template v-else>
        <div class="tip">{{ t('单个文件不得超过 10MB，您还可上传 {0} 份。照片将去除拍摄位置等信息。', [volLeft]) }}</div>
        <div class="tip">{{ t('上传的文件默认仅管理者和您可见，管理者可按需将其公开给其他正式志愿者。') }}</div>
      </template>
      <template #footer>
        <el-button :disabled="up.busy" @click="up.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="up.busy" @click="doUpload">{{ t('开始上传') }}</el-button>
      </template>
    </el-dialog>

    <!-- 添加链接 -->
    <el-dialog v-model="link.visible" :title="t('添加链接')" :width="dialogWidth('480px')" append-to-body>
      <el-form label-position="top">
        <el-form-item :label="t('名称')" required>
          <el-input v-model="link.title" maxlength="160" :placeholder="t('如：岗前培训视频')" />
        </el-form-item>
        <el-form-item :label="t('链接')" required>
          <el-input v-model="link.url" placeholder="https://..." />
        </el-form-item>
        <el-form-item :label="t('可见范围')">
          <VisRadios v-model:vis="link.vis" v-model:posts="link.posts" :options="data?.posts || []"
                     :private-label="t('仅管理者')" />
        </el-form-item>
      </el-form>
      <el-checkbox v-model="link.notify" :disabled="link.vis === 'admin'">{{ t('通知能看到的人') }}</el-checkbox>
      <template #footer>
        <el-button @click="link.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="link.busy" @click="doLink">{{ t('确定') }}</el-button>
      </template>
    </el-dialog>

    <!-- 修改可见范围 -->
    <el-dialog v-model="vis.visible" :title="t('修改可见范围')" :width="dialogWidth('480px')" append-to-body>
      <div v-if="vis.files.length > 1" class="tip">{{ t('将修改 {0} 个文件的可见范围', [vis.files.length]) }}</div>
      <VisRadios v-model:vis="vis.vis" v-model:posts="vis.posts" :options="data?.posts || []"
                 :private-label="vis.files.some(f => f.by_volunteer) ? t('仅管理者和上传人') : t('仅管理者')" />
      <template #footer>
        <el-button @click="vis.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="vis.busy" @click="doVis">{{ t('确定') }}</el-button>
      </template>
    </el-dialog>

    <!-- 志愿者上传设置 -->
    <el-dialog v-model="setting.visible" :title="t('志愿者上传设置')" :width="dialogWidth('480px')" append-to-body>
      <div class="switch-row">
        <span>{{ t('允许志愿者上传') }}</span>
        <el-switch v-model="setting.on" />
      </div>
      <div class="field-label">{{ t('谁能传') }}</div>
      <el-radio-group v-model="setting.range" class="col">
        <el-radio value="all">{{ t('全体正式志愿者') }}</el-radio>
        <el-radio value="posts">{{ t('指定岗位的正式志愿者') }}</el-radio>
      </el-radio-group>
      <el-checkbox-group v-if="setting.range === 'posts'" v-model="setting.posts" class="posts">
        <el-checkbox v-for="p in data?.posts || []" :key="p.id" :value="p.id">{{ p.name }}</el-checkbox>
      </el-checkbox-group>
      <div class="tip">{{ t('候补中的志愿者不能上传。每人最多 10 份，每份不得超过 10MB。') }}</div>
      <div v-if="data?.upload.on" class="tip">{{ t('关闭后志愿者将无法上传，已上传的文件不受影响。') }}</div>
      <template #footer>
        <el-button @click="setting.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="setting.busy" @click="doSettings">{{ t('保存') }}</el-button>
      </template>
    </el-dialog>

    <!-- 新建文件夹、重命名 -->
    <el-dialog v-model="naming.visible" :title="naming.folder ? t('重命名') : t('新建文件夹')"
               :width="dialogWidth('420px')" append-to-body>
      <el-input v-model="naming.name" maxlength="64" :placeholder="t('文件夹名称')"
                @keyup.enter="doNaming" />
      <template #footer>
        <el-button @click="naming.visible = false">{{ t('取消') }}</el-button>
        <el-button type="primary" :loading="naming.busy" @click="doNaming">{{ t('确定') }}</el-button>
      </template>
    </el-dialog>

    <!-- 预览 -->
    <el-dialog v-model="pv.visible" :title="pv.file?.title || ''" :width="dialogWidth('680px')"
               append-to-body class="pv-dialog" @closed="releasePreview">
      <div v-if="pv.file" class="pv-box" v-loading="pv.loading">
        <img v-if="pv.src && pv.kind === 'img'" :src="pv.src" :alt="pv.file.title">
        <iframe v-else-if="pv.src && pv.kind === 'pdf'" :src="pv.src" :title="pv.file.title" />
        <video v-else-if="pv.src && pv.kind === 'vid'" :src="pv.src" controls />
        <div v-else-if="!pv.loading" class="pv-no">{{ t('此类型文件不支持在线预览，请下载后查看') }}</div>
      </div>
      <div v-if="pv.file" class="pv-meta">
        <el-tag size="small" :type="visTag(pv.file).type" effect="plain">{{ visTag(pv.file).text }}</el-tag>
        <span class="dim">{{ uploaderText(pv.file, true) }} · {{ sizeOrLink(pv.file) }} · {{ timeText(pv.file.created_at) }}</span>
      </div>
      <template #footer>
        <div class="pv-foot">
          <el-button :disabled="!pvPrev" @click="preview(pvPrev)">{{ t('上一个') }}</el-button>
          <el-button :disabled="!pvNext" @click="preview(pvNext)">{{ t('下一个') }}</el-button>
          <span class="sp" />
          <el-button type="primary" @click="downloadOne(pv.file)">{{ t('下载') }}</el-button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, authHeaders, download, postForm } from '../api'
import { dialogWidth, useNarrow } from '../composables/useNarrow'
import { t } from '../i18n'
import LibraryThumb from './LibraryThumb.vue'
import VisRadios from './LibraryVisRadios.vue'

const props = defineProps({
  activityId: { type: String, required: true },
  // 管理端（活动管理页的页签）还是志愿者端（详情页的弹窗）
  staff: { type: Boolean, default: false },
  // 从岗位设置跳过来：只看对这个岗位可见的资料
  postFilter: { type: String, default: '' },
})
const emit = defineEmits(['changed'])

const DISK_LOW = '服务器存储空间不足，已暂停上传，请联系管理员。'
const VOL_FILE_MAX = 10 * 1024 * 1024
const KIND_LABEL = { img: 'IMG', pdf: 'PDF', doc: 'DOC', ppt: 'PPT', xls: 'XLS', vid: 'VID',
                     zip: 'ZIP', link: 'LINK', other: 'FILE' }

const narrow = useNarrow()
const data = ref(null)
const loading = ref(false)
// 每次打开默认列表，不记上次的视图（2026-12-16 马霄宇定）
const view = ref('list')
const path = ref([])
const q = ref('')
const uploader = ref('')
const post = ref(props.postFilter)  // vuecheck: script-only
const selected = ref([])
const selMode = ref(false)
const tableRef = ref(null)
const pickRef = ref(null)

watch(() => props.postFilter, v => { post.value = v; path.value = []; clearSel() })

const base = computed(() => (props.staff  // vuecheck: script-only
  ? `/api/staff/activities/${props.activityId}/library`
  : `/api/activities/${props.activityId}/library`))

async function load() {
  loading.value = true
  try {
    data.value = await api.get(base.value)
    // 文件夹被删了（别人删的、或刚删的）就退回根目录
    const ids = new Set(data.value.folders.map(f => f.id))
    if (path.value.some(id => !ids.has(id))) path.value = []
    const alive = new Set(data.value.files.map(f => f.id))
    selected.value = selected.value.filter(f => alive.has(f.id))
  } finally {
    loading.value = false
  }
}
load()
defineExpose({ load })

// ---------------------------------------------------------------- 显示

const folderById = computed(() => new Map((data.value?.folders || []).map(f => [f.id, f])))  // vuecheck: script-only
const pathFolders = computed(() => path.value.map(id => folderById.value.get(id)).filter(Boolean))
const cur = computed(() => (path.value.length ? path.value[path.value.length - 1] : null))  // vuecheck: script-only
const filtering = computed(() => !!(q.value.trim() || uploader.value || post.value))
const postNames = computed(() => data.value?.post_names || {})  // vuecheck: script-only

const filterLabel = computed(() => {
  const parts = []
  if (post.value) parts.push(postNames.value[post.value] || '')
  if (uploader.value === '__staff') parts.push(t('管理者上传的'))
  else if (uploader.value) parts.push(uploaders.value.find(u => u.id === uploader.value)?.name || '')
  if (q.value.trim()) parts.push(`“${q.value.trim()}”`)
  return parts.filter(Boolean).join(' · ')
})

const uploaders = computed(() => {
  const m = new Map()
  for (const f of data.value?.files || []) {
    if (!f.by_volunteer || !f.uploader) continue
    const key = `${f.uploader.name}|${f.uploader.student_id || ''}`
    const row = m.get(key) || { id: key, name: f.uploader.name, n: 0 }
    row.n += 1
    m.set(key, row)
  }
  return [...m.values()]
})

function uploaderKey(f) {
  return f.uploader ? `${f.uploader.name}|${f.uploader.student_id || ''}` : ''
}

const items = computed(() => {
  const files = data.value?.files || []
  if (filtering.value) {
    const kw = q.value.trim().toLowerCase()
    let fs = files
    if (post.value) fs = fs.filter(f => f.visibility === 'posts' && f.posts.includes(post.value))
    if (uploader.value === '__staff') fs = fs.filter(f => !f.by_volunteer)
    else if (uploader.value) fs = fs.filter(f => uploaderKey(f) === uploader.value)
    if (kw) fs = fs.filter(f => f.title.toLowerCase().includes(kw))
    return { folders: [], files: fs }
  }
  return {
    folders: (data.value?.folders || []).filter(f => (f.parent_id || null) === cur.value),
    files: files.filter(f => (f.folder_id || null) === cur.value),
  }
})

const tableRows = computed(() => [
  ...items.value.folders.map(f => ({ key: `d:${f.id}`, type: 'folder', f })),
  ...items.value.files.map(f => ({ key: f.id, type: 'file', f })),
])

/** 文件夹里（含下层）有几个文件。 */
function folderCount(id) {
  const kids = new Map()
  for (const f of data.value?.folders || []) {
    if (!kids.has(f.parent_id)) kids.set(f.parent_id, [])
    kids.get(f.parent_id).push(f.id)
  }
  const all = new Set()
  const todo = [id]
  while (todo.length) {
    const x = todo.pop()
    if (all.has(x)) continue
    all.add(x)
    todo.push(...(kids.get(x) || []))
  }
  return (data.value?.files || []).filter(f => all.has(f.folder_id)).length
}

function folderName(f) { return f.system ? t(f.name) : f.name }
function folderPath(f) {
  const names = []
  let x = f
  while (x) {
    names.unshift(folderName(x))
    x = x.parent_id ? folderById.value.get(x.parent_id) : null
  }
  return names.join(' ／ ')
}

const emptyText = computed(() => {
  if (filtering.value) return t('暂无符合条件的文件')
  if (!props.staff && !path.value.length) return t('管理者暂未上传活动资料')
  return t('该文件夹暂无文件')
})

const usedPercent = computed(() => {
  if (!data.value?.quota) return 0
  return Math.min(100, Math.round((data.value.used / data.value.quota) * 100))
})

const uploadRangeText = computed(() => {
  const posts = data.value?.upload?.posts || []
  if (!posts.length) return t('全体正式志愿者')
  return posts.map(p => postNames.value[p] || '').filter(Boolean).join('、')
})

const volLeft = computed(() => (data.value?.upload
  ? Math.max(0, (data.value.upload.max || 10) - (data.value.upload.count || 0)) : 0))

const canUpload = computed(() => {
  const d = data.value
  if (!d || d.disk_low) return false
  if (props.staff) return true
  return !d.upload.reason && volLeft.value > 0
})

function kindOf(f) {
  if (f.kind === 'link') return 'link'
  const e = f.ext || ''
  if (['jpg', 'jpeg', 'png', 'gif', 'heic', 'webp'].includes(e)) return 'img'
  if (e === 'pdf') return 'pdf'
  if (['doc', 'docx'].includes(e)) return 'doc'
  if (['ppt', 'pptx'].includes(e)) return 'ppt'
  if (['xls', 'xlsx', 'csv'].includes(e)) return 'xls'
  if (['mp4', 'mov'].includes(e)) return 'vid'
  if (['zip', 'rar', '7z'].includes(e)) return 'zip'
  return 'other'
}

function visTag(f) {
  if (f.visibility === 'all') return { text: t('全体正式志愿者'), type: 'success', full: '' }
  if (f.visibility === 'posts') {
    const names = f.posts.map(p => postNames.value[p]).filter(Boolean)
    const text = names.length <= 2 ? names.join('、')
      : t('{0}等 {1} 个岗位', [names[0], names.length])
    return { text, type: 'primary', full: names.length > 2 ? names.join('、') : '' }
  }
  if (f.by_volunteer) {
    return { text: props.staff ? t('仅管理者和上传人') : t('仅管理者和我'), type: 'warning', full: '' }
  }
  return { text: t('仅管理者'), type: 'info', full: '' }
}

function uploaderText(f, withId = false) {
  if (!f.uploader) return t('管理者')
  return withId && f.uploader.student_id ? `${f.uploader.name} ${f.uploader.student_id}` : f.uploader.name
}

function sizeText(bytes) {
  const b = bytes || 0
  if (b >= 1024 * 1024 * 1024) return `${(b / 1024 / 1024 / 1024).toFixed(2)}GB`
  if (b >= 1024 * 1024) return `${(b / 1024 / 1024).toFixed(1)}MB`
  return `${Math.max(b ? 1 : 0, Math.round(b / 1024))}KB`
}
function sizeOrLink(f) { return f.kind === 'link' ? t('外部链接') : sizeText(f.size) }
function timeText(iso) { return iso ? iso.slice(5, 16).replace('T', ' ') : '' }

// 部门成员（can_write 为假）不给打包下载，多选时逐个下
const canZip = computed(() => props.staff && data.value?.can_write !== false)
function canDelete(f) { return props.staff ? data.value?.can_write !== false : f.mine }

// ---------------------------------------------------------------- 导航与选择

function enter(f) { path.value = [...path.value, f.id]; q.value = ''; uploader.value = ''; clearSel() }
function go(i) { path.value = i < 0 ? [] : path.value.slice(0, i + 1); clearSel() }
function resetFilter() { q.value = ''; uploader.value = ''; post.value = ''; path.value = []; clearSel() }
function isSel(f) { return selected.value.some(x => x.id === f.id) }
function toggle(f) {
  selected.value = isSel(f) ? selected.value.filter(x => x.id !== f.id) : [...selected.value, f]
}
function clearSel() {
  selected.value = []
  tableRef.value?.clearSelection()
}
function onSelChange(rows) { selected.value = rows.filter(r => r.type === 'file').map(r => r.f) }
function toggleSelMode() { selMode.value = !selMode.value; clearSel() }

function rowCommand(cmd, f) {
  if (cmd === 'download') downloadOne(f)
  else if (cmd === 'vis') openVis([f])
  else if (cmd === 'delete') askDelete([f])
}

// ---------------------------------------------------------------- 下载与预览

function today() {
  const d = new Date()
  return `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`
}
function dlName(f) {
  return props.staff && f.by_volunteer && f.uploader?.student_id
    ? `${f.uploader.name}-${f.uploader.student_id}-${f.title}` : f.title
}

async function downloadOne(f) {
  if (f.kind === 'link') {
    window.open(f.url, '_blank', 'noopener')
    return
  }
  ElMessage.success(t('开始下载：{0}', [dlName(f)]))
  await download(`/api/library/${f.id}`)
}

async function downloadMany(list) {
  const files = list.filter(f => f.kind === 'file')
  if (canZip.value && files.length > 1) {
    ElMessage.success(t('开始下载：{0}', [`${data.value.activity.title}-活动资料-${today()}.zip`]))
    await download(`${base.value}.zip?ids=${files.map(f => f.id).join(',')}`)
    return
  }
  for (const f of list) await downloadOne(f)
}

const pv = reactive({ visible: false, file: null, src: '', kind: '', loading: false })
let pvSeq = 0
const pvList = computed(() => items.value.files)  // vuecheck: script-only
const pvIndex = computed(() => pvList.value.findIndex(f => f.id === pv.file?.id))  // vuecheck: script-only
const pvPrev = computed(() => (pvIndex.value > 0 ? pvList.value[pvIndex.value - 1] : null))
const pvNext = computed(() => (pvIndex.value >= 0 ? pvList.value[pvIndex.value + 1] || null : null))

function releasePreview() {
  pvSeq += 1
  if (pv.src) URL.revokeObjectURL(pv.src)
  pv.src = ''
}

async function preview(f) {
  if (!f) return
  if (f.kind === 'link') {
    window.open(f.url, '_blank', 'noopener')
    return
  }
  releasePreview()
  pv.file = f
  pv.visible = true
  const k = kindOf(f)
  pv.kind = k === 'img' && f.ext === 'heic' ? '' : k
  if (!f.inline) return
  const mine = pvSeq
  pv.loading = true
  try {
    // 预览要鉴权：带着请求头取回来转成本地地址（同反馈截图，见 composables/authedImage）
    const resp = await fetch(`/api/library/${f.id}?inline=1`, { headers: authHeaders() })
    if (mine !== pvSeq || !resp.ok) return
    const url = URL.createObjectURL(await resp.blob())
    if (mine !== pvSeq) { URL.revokeObjectURL(url); return }
    pv.src = url
  } catch {
    // 取不到就显示「不支持在线预览」，下载按钮照常能用
  } finally {
    if (mine === pvSeq) pv.loading = false
  }
}

// ---------------------------------------------------------------- 上传

const up = reactive({ visible: false, files: [], folder: '', vis: 'all', posts: [], notify: true, busy: false })

function openUpload() {
  if (!props.staff && volLeft.value <= 0) {
    ElMessage.warning(t('您在本活动已上传 10 份，请删除部分文件后重新上传'))
    return
  }
  Object.assign(up, { visible: true, files: [], folder: cur.value || '', vis: 'all',
                      posts: post.value ? [post.value] : [], notify: true, busy: false })
  if (post.value) up.vis = 'posts'
}
function addPicked(files) { up.files.push(...files) }
function onPick(e) {
  addPicked([...(e.target.files || [])])
  e.target.value = ''
}
function tooBig(file) { return !props.staff && file.size > VOL_FILE_MAX }

async function doUpload() {
  if (!up.files.length) {
    pickRef.value?.click()
    return
  }
  if (props.staff && up.vis === 'posts' && !up.posts.length) {
    ElMessage.warning(t('请至少选择一个岗位'))
    return
  }
  let take = up.files
  if (!props.staff) {
    const fit = up.files.filter(f => !tooBig(f))
    take = fit.slice(0, volLeft.value)
    if (fit.length > take.length) {
      ElMessage.warning(t('您还可上传 {0} 份，另外 {1} 份未上传', [take.length, fit.length - take.length]))
    }
    if (!take.length) return
  }
  up.busy = true
  let done = 0
  try {
    // 一份一个请求：几十兆的几份凑一个请求会被网关按大小拦下，也看不出是哪份没传上
    for (const file of take) {
      const form = new FormData()
      form.append('files', file)
      if (props.staff) {
        form.append('folder_id', up.folder)
        form.append('visibility', up.vis)
        form.append('posts', JSON.stringify(up.vis === 'posts' ? up.posts : []))
        // 一批只通知一次：最后一份带上「通知」，通知里写的是这一份的文件名
        form.append('notify', up.notify && up.vis !== 'admin' && done === take.length - 1 ? 'true' : 'false')
      }
      const r = await postForm(`${base.value}/files`, form)
      if (r.too_big?.length) {
        ElMessage.warning(props.staff
          ? t('「{0}」超过 {1}MB，未上传', [r.too_big[0], r.limit_mb])
          : t('「{0}」超过 10MB，未上传', [r.too_big[0]]))
      }
      done += r.uploaded || 0
    }
  } catch {
    // 接口层已经提示过；传上去的几份照样算数
  } finally {
    up.busy = false
  }
  if (done) {
    ElMessage.success(t('已上传 {0} 个文件', [done]))
    up.visible = false
    emit('changed')
  }
  await load()
}

// ---------------------------------------------------------------- 链接

const link = reactive({ visible: false, title: '', url: '', vis: 'all', posts: [], notify: true, busy: false })
function openLink() {
  Object.assign(link, { visible: true, title: '', url: '', vis: 'all', posts: [], notify: true })
}
async function doLink() {
  if (link.vis === 'posts' && !link.posts.length) {
    ElMessage.warning(t('请至少选择一个岗位'))
    return
  }
  link.busy = true
  try {
    await api.post(`${base.value}/links`, {
      title: link.title, url: link.url, folder_id: cur.value || '', visibility: link.vis,
      posts: link.vis === 'posts' ? link.posts : [], notify: link.notify && link.vis !== 'admin',
    })
    link.visible = false
    ElMessage.success(t('已保存'))
    await load()
  } catch { /* 已提示 */ } finally {
    link.busy = false
  }
}

// ---------------------------------------------------------------- 可见范围

const vis = reactive({ visible: false, files: [], vis: 'all', posts: [], busy: false })
function openVis(files) {
  const f = files[0]
  Object.assign(vis, {
    visible: true, files: [...files], busy: false,
    vis: files.length === 1 ? f.visibility : 'admin',
    posts: files.length === 1 && f.visibility === 'posts' ? [...f.posts] : [],
  })
}
async function doVis() {
  if (vis.vis === 'posts' && !vis.posts.length) {
    ElMessage.warning(t('请至少选择一个岗位'))
    return
  }
  vis.busy = true
  try {
    await api.post(`${base.value}/visibility`, {
      ids: vis.files.map(f => f.id), visibility: vis.vis,
      posts: vis.vis === 'posts' ? vis.posts : [],
    })
    vis.visible = false
    ElMessage.success(t('已修改可见范围'))
    clearSel()
    await load()
  } catch { /* 已提示 */ } finally {
    vis.busy = false
  }
}

// ---------------------------------------------------------------- 删除

async function askDelete(files) {
  if (!props.staff && files.some(f => !f.mine)) {
    ElMessage.warning(t('所选文件中含他人上传的文件，您仅可删除自己上传的文件'))
    return
  }
  const msg = files.length === 1
    ? t('确定删除「{0}」？删除后无法恢复。', [files[0].title])
    : t('确定删除选中的 {0} 个文件？删除后无法恢复。', [files.length])
  try {
    await ElMessageBox.confirm(msg, t('删除文件'), {
      type: 'warning', confirmButtonText: t('删除'), cancelButtonText: t('取消'),
      confirmButtonClass: 'el-button--danger',
    })
  } catch { return }
  try {
    await api.post(`${base.value}/delete`, { ids: files.map(f => f.id) })
    ElMessage.success(t('已删除'))
    pv.visible = false
    clearSel()
    emit('changed')
  } catch { /* 已提示 */ }
  await load()
}

async function askDeleteFolder(f) {
  try {
    await ElMessageBox.confirm(
      t('确定删除文件夹「{0}」？其中的 {1} 个文件将一并删除，无法恢复。', [f.name, folderCount(f.id)]),
      t('删除文件'),
      { type: 'warning', confirmButtonText: t('删除'), cancelButtonText: t('取消'),
        confirmButtonClass: 'el-button--danger' })
  } catch { return }
  try {
    await api.del(`/api/staff/library/folders/${f.id}`)
    ElMessage.success(t('已删除'))
    emit('changed')
  } catch { /* 已提示 */ }
  await load()
}

// ---------------------------------------------------------------- 文件夹

const naming = reactive({ visible: false, folder: null, name: '', busy: false })
function openNewFolder() { Object.assign(naming, { visible: true, folder: null, name: '', busy: false }) }
function openRename(f) { Object.assign(naming, { visible: true, folder: f, name: f.name, busy: false }) }
async function doNaming() {
  if (!naming.name.trim()) return
  naming.busy = true
  try {
    if (naming.folder) {
      await api.patch(`/api/staff/library/folders/${naming.folder.id}`, { name: naming.name })
    } else {
      await api.post(`${base.value}/folders`, { name: naming.name, parent_id: cur.value || '' })
    }
    naming.visible = false
    await load()
  } catch { /* 已提示 */ } finally {
    naming.busy = false
  }
}

// ---------------------------------------------------------------- 志愿者上传设置

const setting = reactive({ visible: false, on: false, range: 'all', posts: [], busy: false })
function openSettings() {
  const u = data.value.upload
  Object.assign(setting, { visible: true, on: u.on, range: u.posts.length ? 'posts' : 'all',
                           posts: [...u.posts], busy: false })
}
async function doSettings() {
  if (setting.range === 'posts' && !setting.posts.length) {
    ElMessage.warning(t('请至少选择一个岗位'))
    return
  }
  setting.busy = true
  try {
    await api.put(`${base.value}/settings`, { on: setting.on, range: setting.range,
                                             posts: setting.posts })
    setting.visible = false
    ElMessage.success(t('已保存'))
    await load()
  } catch { /* 已提示 */ } finally {
    setting.busy = false
  }
}
</script>

<style scoped>
.lib-head { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
.lib-title { font-size: 16px; font-weight: 600; }
.sp { flex: 1; }
.dim { color: var(--el-text-color-secondary); font-size: 12px; }
.quota { display: inline-flex; align-items: center; gap: 8px; font-size: 12px; color: var(--el-text-color-regular); }
.quota-bar { width: 120px; }
.lib-card :deep(.lib-card-body) { padding: 0; }
.lib-bar { display: flex; align-items: center; gap: 8px; padding: 12px; flex-wrap: wrap;
  border-bottom: 1px solid var(--el-border-color-lighter); }
.lib-bar-2 { border-bottom: none; padding-top: 0; }
.lib-bar .el-button + .el-button { margin-left: 0; }
.up-filter { width: 150px; }
.search { width: 160px; }
.search-m { flex: 1; min-width: 0; }
.up-filter-m { width: 120px; }
.notice { margin: 12px 12px 0; padding: 8px 12px; border-radius: 4px; font-size: 12px;
  background: var(--el-fill-color-light); color: var(--el-text-color-regular); }
.notice.warn { background: var(--el-color-warning-light-9); color: var(--el-color-warning-dark-2); }
.crumb { padding: 12px 12px 8px; font-size: 13px; color: var(--el-text-color-secondary); }
.crumb a { color: var(--el-text-color-regular); cursor: pointer; }
.crumb a:hover { color: var(--el-color-primary); }
.crumb b { color: var(--el-text-color-primary); font-weight: 500; }
.batch { display: flex; align-items: center; gap: 8px; padding: 8px 12px; font-size: 13px;
  background: var(--el-color-primary-light-9); }
.batch .el-button + .el-button { margin-left: 0; }
.empty { padding: 24px 12px; }
.fname { display: flex; align-items: center; gap: 8px; cursor: pointer; }
.fname:hover .nm { color: var(--el-color-primary); }
.ico { width: 28px; height: 28px; border-radius: 4px; display: inline-flex; align-items: center;
  justify-content: center; font-size: 10px; font-weight: 700; color: #fff; flex: none;
  background: #a0a6b0; }
.ico.folder, .thumb.folder { background: #f5c04a; color: #8a6a10; font-size: 16px; }
.img { background: #3aa676; } .pdf { background: #d9534f; } .doc { background: #3f7fd8; }
.ppt { background: #e2773e; } .xls { background: #2f9b5d; } .vid { background: #7b5cd6; }
.zip { background: #8a8f99; } .link { background: #409eff; } .other { background: #a0a6b0; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 12px; padding: 12px; }
.gi { position: relative; border: 1px solid var(--el-border-color-lighter); border-radius: 4px;
  padding: 8px; cursor: pointer; background: #fff; }
.gi:hover { border-color: var(--el-color-primary-light-5); }
.gi.sel { border-color: var(--el-color-primary); background: var(--el-color-primary-light-9); }
.gi .cb { position: absolute; top: 4px; left: 8px; z-index: 1; }
.gi .thumb { height: 96px; border-radius: 4px; display: flex; align-items: center; justify-content: center;
  margin-bottom: 8px; font-weight: 700; color: #fff; font-size: 16px; overflow: hidden; }
.gi .nm { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tagline { margin: 4px 0; }
.mlist { padding-bottom: 8px; }
.mrow { display: flex; align-items: center; gap: 12px; padding: 12px; cursor: pointer;
  border-bottom: 1px solid var(--el-border-color-extra-light); }
.mrow.sel { background: var(--el-color-primary-light-9); }
.mrow .info { flex: 1; min-width: 0; }
.mrow .nm { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.more { font-size: 18px; color: var(--el-text-color-secondary); }
.mbatch { position: sticky; bottom: 0; display: flex; justify-content: space-around; gap: 8px;
  padding: 8px; background: #fff; border-top: 1px solid var(--el-border-color-lighter); z-index: 5; }
.fab { position: fixed; right: 16px; bottom: 24px; width: 48px; height: 48px; font-size: 24px; z-index: 2100; }
.drop { border: 1px dashed var(--el-border-color); border-radius: 4px; padding: 24px; text-align: center;
  color: var(--el-text-color-secondary); background: var(--el-fill-color-lighter); cursor: pointer; }
.drop b { color: var(--el-color-primary); font-weight: 500; }
.pick-m { width: 100%; }
.hidden-input { display: none; }
.tip { font-size: 12px; color: var(--el-text-color-secondary); margin-top: 4px; }
.picked { display: flex; align-items: center; gap: 8px; font-size: 13px; margin-top: 8px; }
.picked .nm { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.picked .bad { color: var(--el-color-danger); font-size: 12px; }
.up-form { margin-top: 12px; }
.switch-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.field-label { font-size: 13px; color: var(--el-text-color-primary); margin-bottom: 4px; }
.col { display: flex; flex-direction: column; align-items: flex-start; }
.posts { display: flex; flex-wrap: wrap; gap: 4px 12px; margin: 4px 0 8px 24px; }
.pv-box { min-height: 240px; display: flex; align-items: center; justify-content: center;
  background: var(--el-fill-color-lighter); border-radius: 4px; overflow: hidden; }
.pv-box img { max-width: 100%; max-height: 60vh; }
.pv-box iframe { width: 100%; height: 60vh; border: none; }
.pv-box video { max-width: 100%; max-height: 60vh; }
.pv-no { color: var(--el-text-color-secondary); font-size: 14px; padding: 24px; }
.pv-meta { display: flex; align-items: center; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
.pv-foot { display: flex; align-items: center; gap: 8px; }
.pv-foot .el-button + .el-button { margin-left: 0; }
</style>
