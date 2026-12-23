<template>
  <div class="page page-wide" v-if="loading && !act" v-loading="loading" style="min-height:300px"></div>
  <div class="page page-wide" v-else-if="notFound">
    <el-result icon="warning" title="活动不存在"
               sub-title="可能已被删除，或演示数据重置后 ID 已变化">
      <template #extra>
        <el-button type="primary" @click="$router.push('/manage')">返回活动列表</el-button>
      </template>
    </el-result>
  </div>
  <div class="page page-wide" v-else-if="loadError">
    <el-result icon="error" :title="'加载失败：' + loadError">
      <template #extra>
        <el-button type="primary" @click="loadAll">重试</el-button>
        <el-button @click="$router.push('/manage')">返回活动列表</el-button>
      </template>
    </el-result>
  </div>
  <div class="page page-wide" v-else-if="act">
    <!-- 志愿者档案与违规登记：都从名单里点进来，限本活动的人 -->
    <ArchiveDrawer ref="archiveDrawer" />
    <ViolationDialog ref="violationDlg" :activity-id="activityId" @saved="loadAll" />

    <el-page-header @back="$router.push('/manage')" title="返回列表">
      <!-- 标题与副信息各占一行：一行挤不下活动名+状态+时间地点 -->
      <template #content>
        <div class="hd-title">
          <b>{{ act.title }}</b>
          <el-tag size="small" :type="headStatus.type">{{ headStatus.label }}</el-tag>
          <el-tag v-if="act.urgent" size="small" type="danger" effect="dark">急招</el-tag>
          <el-tag v-if="isRecord" size="small" type="info" effect="plain">不公开·时长补录</el-tag>
        </div>
        <div class="hd-meta dim">{{ act.time_text }} · {{ act.location || '待定' }}</div>
      </template>
      <template #extra>
        <!-- 「调整岗位」只在岗位设置那一页出现一次，页头不重复放 -->
        <!-- 结束之后不再招募，招募文案与二维码用不上了 -->
        <el-button v-if="!isRecord && !isOver" @click="openPoster">活动招募</el-button>
        <!-- 急招置顶：全校层面的调度，只给会长团/管理员 -->
        <el-button v-if="canSee.pin() && act.status === 'published'"
                   :type="act.pinned ? 'danger' : 'default'" :plain="act.pinned"
                   :loading="pinBusy" @click="togglePin">
          {{ act.pinned ? '取消急招置顶' : '置顶为急招' }}
        </el-button>
        <!-- 结束后、时长提交审核前活动信息仍可改（见后端 after_finish_settings_open） -->
        <el-button v-if="!isOver || act.settings_open" @click="editBase = true">编辑基本信息</el-button>
        <!-- 暂停招募管的是整个活动的报名期（提前截止），和岗位上的「暂停报名」不是一回事 -->
        <el-popconfirm v-if="act.status === 'published'"
                       title="暂停招募后不再接受新报名和候补，确认暂停？"
                       @confirm="transition('close')">
          <template #reference><el-button type="warning">暂停招募</el-button></template>
        </el-popconfirm>
        <el-button v-else-if="act.status === 'closed'" type="warning" plain
                   @click="openReopen">恢复招募</el-button>
        <!-- 只在「已截止」时出现：报名还开着就宣布结束，等于让正在报名的人
             报进一个已经收摊的活动 -->
        <el-popconfirm v-if="act.status === 'closed'"
                       title="结束活动后不能再修改活动信息，确认结束？"
                       @confirm="transition('finish')">
          <template #reference><el-button type="danger">结束活动</el-button></template>
        </el-popconfirm>
        <!-- 撤回发布：没人报名、候补、待确认或申请中时才能点，有人时置灰并说人数。
             禁用的按钮收不到鼠标事件，套一层 span 让提示照样出来 -->
        <el-tooltip v-if="canUnpublish" :disabled="!act.unpublish_blockers" placement="bottom"
                    :content="`已有 ${act.unpublish_blockers} 人报名或候补，不能撤回发布`">
          <span class="unpublish-wrap">
            <el-button :disabled="!!act.unpublish_blockers" :loading="unpublishBusy"
                       @click="unpublishAct">撤回发布</el-button>
          </span>
        </el-tooltip>
        <el-button v-if="act.status === 'draft'" type="primary" @click="openSubmit">
          提交审批
        </el-button>
        <!-- 审批人自己打开：直接去审批页办，别的管理者只看到在等谁 -->
        <el-button v-else-if="act.status === 'pending' && approval?.can_decide" type="warning"
                   @click="$router.push({ path: '/approvals', query: { activity: act.id } })">
          去审批
        </el-button>
        <el-tag v-else-if="act.status === 'pending'" type="warning" size="large" effect="dark">
          待 {{ approval?.department || '青协' }} 审批
        </el-tag>
        <!-- 改了一轮发现不对路：还原成进编辑态时的安排，一并恢复报名 -->
        <el-button v-if="act.editing" :loading="lockBusy" @click="discardChanges">
          放弃改动
        </el-button>
        <!-- 编辑态：改完了，让学生看到。待发布的「立即发布」在下面审批通过那一条里 -->
        <el-popconfirm v-if="canPublish" :title="publishConfirm"
                       @confirm="saveAndPublish">
          <template #reference>
            <el-button type="success" :loading="lockBusy">保存并发布</el-button>
          </template>
        </el-popconfirm>
      </template>
    </el-page-header>

    <!-- 审批状态：待审批看到审批人，被驳回看到意见 -->
    <el-alert v-if="act.status === 'pending'" type="warning" show-icon :closable="false"
              :title="`已提交${approval?.department || ''}审批，等待 ${approval?.on_duty
                ? approval.on_duty + '（值班）' : (approval?.assignee || '')} 处理`"
              :description="isRecord
                ? '时长补录活动不公开发布：审批通过后在「名单导入」中导入学号与时长。'
                : act.publish_mode === 'scheduled'
                  ? `审批期间可以继续调整安排。审批通过后，活动将于 ${fmtShortDT(act.publish_at)} 公开发布。`
                  : act.publish_mode === 'auto'
                    ? '审批期间可以继续调整安排，审批通过后活动立即公开发布，到点准时开始报名。'
                    : '审批期间可继续调整安排，审批通过后请点击「立即发布」。'" />
    <!-- 待发布：立即发布，或者定个时刻让系统到点发布 -->
    <el-alert v-else-if="act.status === 'approved'" type="success" show-icon :closable="false"
              :title="act.publish_at
                ? `审批已通过，将于 ${fmtShortDT(act.publish_at)} 自动发布`
                : '审批已通过，可以发布了'">
      <div v-if="approval?.comment">审批意见：{{ approval.comment }}</div>
      <div class="btn-row publish-row">
        <el-popconfirm :title="publishConfirm" @confirm="saveAndPublish">
          <template #reference>
            <el-button type="success" size="small" :loading="lockBusy">立即发布</el-button>
          </template>
        </el-popconfirm>
        <el-button size="small" @click="openSchedule">
          {{ act.publish_at ? '修改发布时间' : '定时发布' }}
        </el-button>
        <el-button v-if="act.publish_at" size="small" :loading="scheduleDlg.busy"
                   @click="cancelSchedule">取消定时</el-button>
      </div>
    </el-alert>
    <el-alert v-else-if="act.status === 'draft' && approval?.comment" type="error" show-icon
              :closable="false" title="审批未通过"
              :description="'意见：' + approval.comment + '；修改后可重新提交。'" />

    <el-alert v-if="act.editing" type="warning" :closable="false" show-icon
              title="正在调整岗位，学生已暂停报名与退选"
              :description="`修改完成后，点击页面顶部的「保存并发布」恢复报名并通知志愿者；如需撤销，点击「放弃改动」还原至进入调整时的安排。超过 ${lockHours} 小时未保存将自动退出编辑。`" />

    <el-tabs v-model="tab" style="margin-top:8px">
      <!-- ============ 概览：发布之后才有报名、签到、时长可看 ============ -->
      <el-tab-pane v-if="isPublic" label="概览" name="overview" lazy>
        <ActivityOverviewCard ref="overviewCard" :activity-id="activityId" />
      </el-tab-pane>

      <!-- ============ 岗位设置 ============ -->
      <el-tab-pane v-if="!isRecord" name="tree">
        <template #label>岗位设置
          <el-badge v-if="treeAlerts.length" value="!" type="danger" />
        </template>
        <el-alert v-if="act.recruit_mode === 'screened'" type="info" :closable="false">
          报名后筛选：志愿者先选择意向岗位，再按岗位填写报名问卷，报名截止后由您在
          「志愿者管理」中录取并确定岗位。报「报名后统一分配」的人勾的是「待分配」，
          录取之后再排岗位。
        </el-alert>
        <el-alert v-else type="info" :closable="false">
          <b>报名即选岗位</b>：志愿者直接挑选岗位；<b>报名后统一分配</b>：尚未敲定岗位具体分工，
          志愿者先报时间，之后在「志愿者管理」分岗位。一条岗位的几个时段要求同一批人，
          不同时段分别招募的分成几条岗位。
        </el-alert>
        <div class="toolbar">
          <el-button plain @click="formDlg = true">{{ formLabel }}</el-button>
          <!-- 整个活动的岗位冲突在一个弹窗里设，岗位表单里不加字段 -->
          <el-button plain data-test="conflict-btn" @click="openConflicts">
            岗位冲突{{ conflictCount ? `（${conflictCount}）` : '' }}
          </el-button>
          <!-- 勾选岗位后批量修改，或交给 AI 改；批量修改、选中同名勾了岗位才出现。
               统一分配那一行是一批不是岗位，改不了岗位字段，只参与批量暂停与确认 -->
          <template v-if="editRows.length">
            <el-button type="primary" plain :disabled="structureLocked"
                       @click="batchDlg = true">批量修改（{{ editRows.length }}）</el-button>
            <el-tooltip content="把和已勾岗位同名的其他时段一起勾上" placement="top">
              <el-button @click="pickSameName">选中同名</el-button>
            </el-tooltip>
          </template>
          <!-- 批量暂停与确认：口径同每行的单个按钮，作用在普通岗位和一批统一分配上，
               分到的岗位跟着它那一批走。不设「全部」按钮，要动全部就先全选 -->
          <template v-if="isPublic && toggleRows.length">
            <el-button :disabled="isOver" :loading="toggleBusy === 'pause'"
                       @click="batchPause(true)">批量暂停</el-button>
            <el-button :disabled="isOver" :loading="toggleBusy === 'resume'"
                       @click="batchPause(false)">批量恢复</el-button>
            <el-button :disabled="isOver" :loading="toggleBusy === 'lock'"
                       @click="batchLock(true)">批量确认名单</el-button>
            <el-button :disabled="isOver" :loading="toggleBusy === 'unlock'"
                       @click="batchLock(false)">批量取消确认</el-button>
          </template>
          <el-button v-if="aiOn && postRows.length" data-test="ai-revise-btn"
                     :disabled="structureLocked || isRecord || isOver"
                     @click="aiRevise?.show()">让 AI 改</el-button>
          <span v-if="editRows.length && structureLocked && !isOver" class="dim">
            批量修改要先进入调整状态
          </span>
          <!-- 筛选活动没有问卷也能发，但筛的时候只剩档案可看：提醒，不拦 -->
          <el-text v-if="screened && !formCount && !isPublic" type="warning" size="small">
            报名后筛选的活动建议设置报名问卷，否则筛选时仅能查看志愿者档案
          </el-text>
          <span v-else-if="screened" class="dim">志愿者申请时填写</span>
        </div>
        <!-- 结束之后名单定死了。时长提交审核前，已有岗位的时段、计时、劳务和
             文字还能直接改（不进调整状态，没人报名可暂停），其余只读 -->
        <el-alert v-if="finishedEdit" type="info" show-icon :closable="false"
                  title="活动已结束。提交时长审核前，仍可修改活动信息和岗位的时段、时长认定、可选劳务和说明文字；活动类型、招募范围和报名时间不得修改。" />
        <el-alert v-else-if="isOver" type="info" show-icon :closable="false"
                  :title="`活动${act.status_label}，安排与信息均为只读`" />
        <el-alert v-else-if="structureLocked" type="info" show-icon :closable="false">
          <template #title>
            当前只读——改岗位要先点击右侧按钮进入调整状态，期间将暂停报名
            <el-button type="warning" size="small" style="margin-left:12px"
                       @click="startEditing">{{ editLabel }}</el-button>
          </template>
        </el-alert>

        <el-alert v-if="treeAlerts.length" type="error" show-icon
                  :closable="false"
                  :title="`有 ${treeAlerts.length} 处尚未完成排班`">
          <div v-for="a in treeAlerts" :key="a.id" style="line-height:1.6">
            <b>{{ a.name }}</b>：{{ a.text }}
          </div>
        </el-alert>

        <PostBatchDialog v-model="batchDlg" :activity-id="activityId" :rows="editRows"
                         :campuses="campuses" :stages="stages" :colleges="colleges"
                         @saved="afterBatch" />
        <!-- 一张岗位表，按开始时间排：普通岗位一行；报名后统一分配一行，截止后分好的
             岗位缩进列在它下面。窄屏同一份行数据铺成卡片 -->
        <DataCards v-if="narrow && postRows.length" ref="postCards" :rows="postRows"
                   title-key="name" row-key="key" selectable
                   @selection-change="onPick"
                   :fields="[{ key: 'typeText', label: '类型' },
                             { key: 'timeText', label: '时段', hideEmpty: true },
                             { key: 'place', label: '地点' },
                             { key: 'countText', label: '名额' },
                             { key: 'reqText', label: '要求', hideEmpty: true },
                             { key: 'training', label: '培训', hideEmpty: true }]">
          <template #extra="{ row }">
            <el-tag v-for="x in row.tags" :key="x.text" size="small" :type="x.type"
                    :effect="x.effect || 'plain'" :title="x.tip"
                    @click="x.onClick && x.onClick()">{{ x.text }}</el-tag>
          </template>
          <template #actions="{ row }">
            <div class="btn-row">
              <template v-if="row.kind !== 'slot' && isPublic">
                <el-button size="small" link :disabled="isOver"
                           @click="row.kind === 'post'
                             ? togglePause('posts', row.p, !row.st.enroll_paused)
                             : togglePause('shifts', row.g, !row.g.enroll_paused)">
                  {{ row.st.enroll_paused ? '恢复报名' : '暂停报名' }}
                </el-button>
                <el-button size="small" link :disabled="isOver"
                           @click="row.kind === 'post'
                             ? toggleLock('posts', row.p, !row.st.locked)
                             : toggleLock('shifts', row.g, !row.g.locked)">
                  {{ row.st.locked ? '取消确认' : '确认名单' }}
                </el-button>
              </template>
              <!-- 开放选岗不用进编辑态：已报名的人都已在那个岗位上，安排不变 -->
              <el-tooltip v-if="row.kind === 'assign'" placement="top"
                          :disabled="!openPickBlock(row.g)" :content="openPickBlock(row.g)">
                <span>
                  <el-popconfirm :width="320" :disabled="!!openPickBlock(row.g)"
                                 :title="openPickTitle(row.g)"
                                 @confirm="openPick(row.g)">
                    <template #reference>
                      <el-button size="small" link type="warning"
                                 :disabled="!!openPickBlock(row.g)">开放选岗</el-button>
                    </template>
                  </el-popconfirm>
                </span>
              </el-tooltip>
              <el-button v-if="row.kind === 'assign'" size="small" link type="primary"
                         :disabled="addLocked" @click="openStation(null, row.g)">添加岗位</el-button>
              <el-button size="small" link type="primary" :disabled="structureLocked"
                         @click="row.kind === 'post' ? openPost(row.p)
                           : row.kind === 'assign' ? openShift(row.g) : openStation(row.p, row.g)">编辑</el-button>
              <el-button v-if="row.kind !== 'assign'" size="small" link :disabled="addLocked"
                         @click="row.kind === 'post' ? openCopyPost(row.p) : copyStation(row.p, row.g)">复制</el-button>
              <el-popconfirm :title="row.kind === 'post' ? `删除岗位「${row.name}」？它的服务时段一并删除。`
                               : row.kind === 'assign' ? `删除「${row.name}」这批报名后统一分配？` : '删除该岗位？'"
                             :disabled="addLocked"
                             @confirm="row.kind === 'post' ? delPost(row.p)
                               : row.kind === 'assign' ? delShift(row.g) : delStation(row.p)">
                <template #reference>
                  <el-button size="small" link type="danger" :disabled="addLocked">删除</el-button>
                </template>
              </el-popconfirm>
            </div>
          </template>
        </DataCards>
        <el-table v-else-if="postRows.length" ref="postTable" :data="postRows" row-key="key"
                  size="small" @selection-change="onPick"
                  :row-class-name="({ row }) => (row.kind === 'slot' ? 'sub-row' : '')">
          <el-table-column type="selection" width="40" reserve-selection />
          <el-table-column label="岗位组" width="110">
            <template #default="{ row }">
              <el-tag v-if="row.p?.group_name" size="small" effect="plain" type="warning">
                {{ row.p.group_name }}
              </el-tag>
              <span v-else class="dim">—</span>
            </template>
          </el-table-column>
          <el-table-column label="岗位" min-width="170">
            <template #default="{ row }">
              <span :class="{ 'sub-name': row.kind === 'slot' }">
                <el-link type="primary" underline="never" style="font-weight:600"
                         @click="row.kind === 'assign' ? showGroupDetail(row.g)
                                 : showStationDetail(row.p, row.kind === 'slot' ? row.g.name : undefined)">
                  {{ row.name }}
                </el-link>
              </span>
              <div v-if="row.tags.length" class="tag-row">
                <el-tag v-for="x in row.tags" :key="x.text" size="small" :type="x.type"
                        :effect="x.effect || 'plain'" :title="x.tip"
                        @click="x.onClick && x.onClick()">{{ x.text }}</el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="类型" width="130">
            <template #default="{ row }">
              <el-tag v-if="row.kind === 'post'" size="small" effect="plain">报名即选岗位</el-tag>
              <el-tag v-else-if="row.kind === 'assign'" size="small" type="warning"
                      effect="plain">报名后统一分配</el-tag>
              <span v-else class="dim">分到的岗位</span>
            </template>
          </el-table-column>
          <el-table-column label="时段" min-width="170">
            <template #default="{ row }">
              <span v-if="row.timeText">{{ row.timeText }}</span>
              <span v-else class="dim">同上</span>
            </template>
          </el-table-column>
          <el-table-column label="服务地点" min-width="120">
            <template #default="{ row }">{{ row.place }}</template>
          </el-table-column>
          <el-table-column label="已报名/名额" width="110">
            <template #default="{ row }">{{ row.countText }}</template>
          </el-table-column>
          <el-table-column label="要求" min-width="100">
            <template #default="{ row }">{{ row.reqText || '不限' }}</template>
          </el-table-column>
          <el-table-column label="服装" width="90">
            <template #default="{ row }">
              <span v-if="!row.p || row.p.attire === 'none'" class="dim">—</span>
              <span v-else>{{ row.p.attire_label }}</span>
            </template>
          </el-table-column>
          <el-table-column label="培训内容" min-width="140" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.training">{{ row.training }}</span>
              <span v-else class="dim">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" :width="isPublic ? 330 : 230" fixed="right">
            <template #default="{ row }">
              <div class="btn-row">
                <template v-if="row.kind !== 'slot' && isPublic">
                  <el-button size="small" link :disabled="isOver"
                             @click="row.kind === 'post'
                               ? togglePause('posts', row.p, !row.st.enroll_paused)
                               : togglePause('shifts', row.g, !row.g.enroll_paused)">
                    {{ row.st.enroll_paused ? '恢复报名' : '暂停报名' }}
                  </el-button>
                  <el-button size="small" link :disabled="isOver"
                             @click="row.kind === 'post'
                               ? toggleLock('posts', row.p, !row.st.locked)
                               : toggleLock('shifts', row.g, !row.g.locked)">
                    {{ row.st.locked ? '取消确认' : '确认名单' }}
                  </el-button>
                </template>
                <!-- 开放选岗不用进编辑态：已报名的人都已在那个岗位上，安排不变 -->
                <el-tooltip v-if="row.kind === 'assign'" placement="top"
                            :disabled="!openPickBlock(row.g)" :content="openPickBlock(row.g)">
                  <span>
                    <el-popconfirm :width="320" :disabled="!!openPickBlock(row.g)"
                                   :title="openPickTitle(row.g)"
                                   @confirm="openPick(row.g)">
                      <template #reference>
                        <el-button size="small" link type="warning"
                                   :disabled="!!openPickBlock(row.g)">开放选岗</el-button>
                      </template>
                    </el-popconfirm>
                  </span>
                </el-tooltip>
                <el-button v-if="row.kind === 'assign'" size="small" link type="primary"
                           :disabled="addLocked" @click="openStation(null, row.g)">添加岗位</el-button>
                <el-button size="small" link type="primary" :disabled="structureLocked"
                           @click="row.kind === 'post' ? openPost(row.p)
                             : row.kind === 'assign' ? openShift(row.g) : openStation(row.p, row.g)">编辑</el-button>
                <el-button v-if="row.kind !== 'assign'" size="small" link :disabled="addLocked"
                           @click="row.kind === 'post' ? openCopyPost(row.p) : copyStation(row.p, row.g)">复制</el-button>
                <el-popconfirm :title="row.kind === 'post' ? `删除岗位「${row.name}」？它的服务时段一并删除。`
                                 : row.kind === 'assign' ? `删除「${row.name}」这批报名后统一分配？` : '删除该岗位？'"
                               :disabled="addLocked"
                               @confirm="row.kind === 'post' ? delPost(row.p)
                                 : row.kind === 'assign' ? delShift(row.g) : delStation(row.p)">
                  <template #reference>
                    <el-button size="small" link type="danger" :disabled="addLocked">删除</el-button>
                  </template>
                </el-popconfirm>
              </div>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-else :image-size="60"
                  description="暂无岗位，请点击下方「新建」添加（岗位自带服务时段）" />
        <!-- 配了 AI 时新建分两条路，和新建活动一样：手动创建 / 智能起草 -->
        <el-dropdown v-if="aiOn && !addLocked" trigger="click" class="new-post"
                     @command="c => (c === 'ai' ? aiDraft?.show() : openPost(null))">
          <el-button style="width:100%" plain dashed>
            <el-icon><Plus /></el-icon>&nbsp;新建<el-icon class="el-icon--right"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="manual">手动创建</el-dropdown-item>
              <el-dropdown-item command="ai">智能起草</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-button v-else style="width:100%;margin-top:12px" plain dashed
                   :disabled="addLocked" @click="openPost(null)">
          <el-icon><Plus /></el-icon>&nbsp;新建
        </el-button>

        <!-- 培训与彩排：挂在整个活动上，按岗位圈人（可以圈好几条岗位），空 = 全体 -->
        <div class="section-title">
          培训与彩排
          <span class="dim">志愿者报名需要培训的岗位时，自动报名培训，可单独请假。培训与彩排可设置独立的签到码与时长</span>
        </div>
        <div v-for="t in act.trainings || []" :key="t.id" class="att-row">
          <el-tag size="small" effect="dark" :type="t.kind === 'training' ? 'success' : 'warning'">
            {{ t.kind_label }}
          </el-tag>
          <b>{{ t.name }}</b>
          <span class="dim">{{ t.time_text }} · {{ t.location || act.location || '地点待定' }}</span>
          <span class="dim">{{ t.hours_label }}</span>
          <el-tag size="small" effect="plain">{{ t.applies_text }}参加</el-tag>
          <el-tag v-if="payByPosition && t.pay_optional" size="small" type="info">可选劳务</el-tag>
          <span class="dim">已带上 {{ t.enrolled }} 人</span>
          <span v-if="t.note" class="dim">备注：{{ t.note }}</span>
          <span class="btn-row" style="margin-left:auto">
            <!-- 结束后、提交时长审核前也能改（时段、计时、劳务和文字） -->
            <el-button size="small" link type="primary" :disabled="structureLocked"
                       @click="openAttached(t)">编辑</el-button>
            <el-popconfirm :title="`删除「${t.name}」？相关签到记录会同时清除`"
                           @confirm="delShift(t)" :disabled="addLocked">
              <template #reference>
                <el-button size="small" link type="danger" :disabled="addLocked">删除</el-button>
              </template>
            </el-popconfirm>
          </span>
        </div>
        <el-button size="small" text type="primary" :disabled="addLocked"
                   @click="openAttached(null)">
          <el-icon><Plus /></el-icon>&nbsp;添加培训 / 彩排
        </el-button>
      </el-tab-pane>

      <!-- ============ 名单导入（补记录活动）============ -->
      <!-- 补记录活动没有场次与报名：志愿者名单由管理者导进来，每行就是一笔时长 -->
      <el-tab-pane v-if="isRecord" label="名单导入" name="records">
        <RecordRosterPanel :activity-id="activityId" @changed="onRecordChanged" />
      </el-tab-pane>

      <!-- ============ 志愿者管理 ============ -->
      <el-tab-pane v-if="isPublic && !isRecord" name="roster">
        <template #label>志愿者管理
          <el-badge v-if="promoPending" value="!" type="danger" />
        </template>

        <!-- 筛选栏：整个活动一张名单，按岗位、日期、状态挑着看。
             一个活动十几个岗位，一场一场翻就看不出「这个人今天到底在哪儿」 -->
        <div class="toolbar">
          <span>岗位</span>
          <el-select v-model="rosterPositions" multiple clearable collapse-tags
                     collapse-tags-tooltip placeholder="全部岗位" style="width:260px">
            <el-option-group v-for="grp in positionGroups" :key="grp.key" :label="grp.label">
              <el-option v-for="p in grp.items" :key="p.id" :value="p.id" :label="p.label" />
            </el-option-group>
          </el-select>
          <span>日期</span>
          <el-select v-model="rosterDay" clearable placeholder="全部日期" style="width:150px">
            <el-option v-for="d in rosterDays" :key="d" :value="d" :label="d" />
          </el-select>
          <el-input v-model="rosterQuery" clearable placeholder="按姓名或学号查找"
                    style="width:180px">
            <template #prefix><el-icon><Search /></el-icon></template>
          </el-input>
          <el-button type="primary" plain @click="openNotify">
            <el-icon><Bell /></el-icon>&nbsp;发送通知
          </el-button>
          <!-- 用主题色（人大红）而不是 danger：平台把 primary 覆盖成了 #ae0b2a，
               danger 那个亮红在这一屏里显得突兀 -->
          <!-- 宽屏靠右；手机上不撑开，余下的几像素空白会把按钮间距拉歪 -->
          <span class="btn-row" :style="narrow ? '' : 'margin-left:auto'">
            <el-button v-if="formCount" type="primary" plain @click="openAnswersExport">
              <el-icon><Download /></el-icon>&nbsp;导出问卷结果
            </el-button>
            <el-button type="primary" @click="doExport">
              <el-icon><Download /></el-icon>&nbsp;导出排班表
            </el-button>
          </span>
        </div>

        <!-- 报名后筛选：先录取，录取的人才进下面的名单 -->
        <ApplicationList v-if="act.recruit_mode === 'screened'" :activity-id="act.id"
                         style="margin-bottom:12px"
                         @archive="openArchive" @changed="loadAll" />

        <!-- 已报名名单整宽；动作按钮在标题行。筛选对下面右栏的候补、退选也生效 -->
        <div class="section-title roster-head" style="margin-top:0">
          <FoldTitle v-model="rosterOpen.enrolled">{{ rosterTitle('enrolled') }}</FoldTitle>
          <span class="roster-actions">
            <!-- 一键分配、导入排班只对「统一分配」有意义（普通岗位的人报名时
                 已各自选好岗位）：筛到某一批时作用于那一批；看全部岗位时，
                 活动里有统一分配就出现，多批时先选是哪一批 -->
            <template v-if="assignEntry">
              <el-button type="primary" :loading="assignPanel?.solving"
                         :disabled="isOver" @click="startAssign('preview')">
                <el-icon><MagicStick /></el-icon>&nbsp;一键分配岗位
              </el-button>
              <!-- 排班表直接拖到按钮上也能导入；这一排都是按钮，不换成上传框 -->
              <el-tooltip content="也可以把排班表直接拖到这个按钮上" placement="top"
                          :disabled="narrow">
                <el-button v-file-drop="{ onFiles: dropImport, accept: '.xlsx', paste: false,
                                          disabled: isOver }"
                           plain :disabled="isOver" @click="startAssign('import')">
                  导入排班
                </el-button>
              </el-tooltip>
            </template>
            <RefreshBar :load="refreshRoster" :at="rosterAt" />
            <el-button type="success" plain :disabled="hoursFrozen"
                       @click="openWalkin">补招志愿者</el-button>
          </span>
        </div>

        <DataCards v-if="narrow" v-show="rosterOpen.enrolled" :rows="rosterRows('enrolled')"
                   title-key="user.name" row-key="enrollment_id" style="margin-bottom:12px"
                   :fields="[{ key: 'user.student_id', label: '学号' },
                             { key: 'position_name', label: '岗位',
                               format: v => v || '待分配' },
                             { key: 'time_text', label: '时段' },
                             { key: 'user.phone', label: '手机号' }]"
                   :empty="rosterEmpty('enrolled')">
          <template v-if="roster.questions?.length" #body="{ row }">
            <AnswerList :answers="row.answers" />
          </template>
          <template #extra="{ row }">
            <el-tag v-if="row.needs_assign" size="small" effect="plain" type="info">
              {{ row.shift_name }}
            </el-tag>
            <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark">组长</el-tag>
            <el-tag v-if="row.source === 'party_school'" size="small" effect="plain">党校</el-tag>
            <el-tag v-if="row.checked_in" size="small" type="success" effect="light">已到岗</el-tag>
            <el-tag v-if="row.status === 'enrolled'" size="small" effect="plain"
                    :type="row.allow_reassign ? 'success' : 'info'">
              {{ row.allow_reassign ? '接受调剂' : '不接受调剂' }}
            </el-tag>
          </template>
          <template #actions="{ row }">
            <el-button v-if="row.status === 'enrolled'" size="small" type="primary" plain
                       :disabled="isOver" @click="openMove(row)">调岗</el-button>
            <el-button v-if="row.is_leader" size="small" link type="warning"
                       :disabled="isOver" @click="setLeader(row, false)">取消组长</el-button>
            <el-button v-else-if="canBeLeader(row)" size="small" link
                       :disabled="isOver" @click="setLeader(row, true)">设为组长</el-button>
            <ScoreAlert :user="row.user" />
            <el-button size="small" link @click="openArchive(row.user)">档案</el-button>
            <el-button size="small" link type="danger"
                       @click="violationDlg.open(row.user)">登记违规</el-button>
          </template>
        </DataCards>
        <el-table v-else :data="rosterRows('enrolled')" size="small" max-height="400"
                  style="margin-bottom:12px" :empty-text="rosterEmpty('enrolled')">
          <el-table-column v-if="roster.questions?.length" type="expand" width="30">
            <template #default="{ row }"><AnswerList :answers="row.answers" /></template>
          </el-table-column>
          <el-table-column label="姓名" width="110">
            <template #default="{row}">
              <ScoreAlert :user="row.user" />
              <el-link type="primary" underline="never" @click="openArchive(row.user)">
                {{ row.user.name }}
              </el-link>
              <el-tag v-if="row.is_leader" size="small" type="warning" effect="dark"
                      style="margin-left:4px">组长</el-tag>
              <el-tooltip v-else-if="row.leader_willing" content="愿意担任组长">
                <el-tag size="small" type="warning" effect="plain"
                        style="margin-left:4px">愿任</el-tag>
              </el-tooltip>
              <el-tag v-if="row.source === 'party_school'" size="small" effect="plain"
                      style="margin-left:4px">党校</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="user.student_id" label="学号" width="110" />
          <el-table-column label="岗位" min-width="150">
            <template #default="{row}">
              <el-tag v-if="row.position_group" size="small" effect="plain"
                      type="warning" style="margin-right:4px">
                {{ row.position_group }}
              </el-tag>
              {{ row.position_name || '待分配' }}
              <el-tag v-if="row.assign_forced" size="small" type="danger">强制</el-tag>
              <!-- 统一分配的岗位要注明是哪一批：几批共用岗位名的时候认得出 -->
              <div v-if="row.needs_assign" class="dim">{{ row.shift_name }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="time_text" label="时段" min-width="150" />
          <el-table-column prop="user.phone" label="手机号" width="120" />
          <el-table-column prop="user.wechat"
                           label="微信号" width="130" />
          <el-table-column label="调剂意愿" width="100">
            <template #default="{row}">
              <el-tag size="small" effect="plain"
                      :type="row.allow_reassign ? 'success' : 'info'">
                {{ row.allow_reassign ? '接受调剂' : '不接受调剂' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="到岗" width="80">
            <template #default="{row}">
              <el-tag v-if="row.checked_in" type="success" size="small" effect="light">✓</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="组长" width="96">
            <template #default="{row}">
              <el-button v-if="row.is_leader" size="small" link type="warning"
                         :disabled="isOver" @click="setLeader(row, false)">取消组长</el-button>
              <el-tooltip v-else-if="canBeLeader(row)" placement="top"
                          content="设为本岗位组组长">
                <el-button size="small" link :disabled="isOver"
                           @click="setLeader(row, true)">
                  设为组长
                </el-button>
              </el-tooltip>
              <span v-else class="dim">—</span>
            </template>
          </el-table-column>
          <el-table-column label="违规" width="70">
            <template #default="{row}">
              <el-button size="small" link type="danger"
                         @click="violationDlg.open(row.user)">登记违规</el-button>
            </template>
          </el-table-column>
          <el-table-column label="调岗" width="80">
            <template #default="{row}">
              <el-button size="small" link type="primary" :disabled="isOver"
                         @click="openMove(row)">调岗</el-button>
            </template>
          </el-table-column>
        </el-table>

        <!-- 下面分两栏（电脑上 2:1，手机上上下堆叠）：
             左栏分配方案 + 人员变动，右栏候补队列 + 培训/彩排请假 + 退选记录 -->
        <el-row :gutter="16" style="margin-top:12px">
          <el-col :xs="24" :md="16">
            <!-- 分配方案：只有筛到「统一分配」时才谈得上排班 -->
            <template v-if="assignShift">
              <div class="section-title" style="margin-top:0">分配方案 · {{ assignShift.name }}</div>
              <AssignPanel ref="assignPanel" :key="assignShift.id" :shift="assignShift"
                           @reload="loadAll" />
            </template>
            <!-- 人员变动流水。没有分配方案时它顶到最上面；没有流水也留标题和空状态，
                 不让左栏空着、右栏两张卡孤零零挂在右边 -->
            <div class="section-title" :style="assignShift ? '' : 'margin-top:0'">
              <FoldTitle v-model="rosterOpen.changes">人员变动</FoldTitle>
            </div>
            <template v-if="rosterShown('changes')">
              <el-timeline v-if="roster.roster_changes?.length">
                <el-timeline-item v-for="(c, i) in roster.roster_changes" :key="i"
                                  :timestamp="fmtDT(c.created_at)" placement="top"
                                  :type="['cancel','abandon','expire'].includes(c.action)
                                         ? 'danger' : 'primary'">
                  <el-tag size="small" effect="plain"
                          :type="['cancel','abandon','expire'].includes(c.action)
                                 ? 'danger' : 'success'">
                    {{ c.action_label }}
                  </el-tag>
                  <span style="margin-left:8px">{{ c.summary }}</span>
                </el-timeline-item>
              </el-timeline>
              <el-empty v-else :image-size="60" description="暂无人员变动" />
            </template>
          </el-col>

          <!-- 右栏（窄）：候补队列、培训/彩排请假、退选记录，块与块之间统一 12px -->
          <el-col :xs="24" :md="8" class="side-stack">
            <el-card shadow="never" class="wl-card">
              <template #header>
                <FoldTitle v-model="rosterOpen.waitlist"><b>候补队列</b></FoldTitle>
                <span class="dim">（{{ rosterRows('waitlist').length }} 人，含待确认）</span></template>
              <div v-show="rosterShown('waitlist')">
              <!-- 候补为什么没自动顶上：按筛选到的岗位各说一句 -->
              <el-alert v-for="g in promoteStops" :key="g.id" type="warning" show-icon
                        :closable="false" :title="`${g.name}：${g.auto_promote_stop}`"
                        style="margin-bottom:8px" />
              <div v-for="w in rosterRows('waitlist')" :key="w.enrollment_id" class="wl-item">
                <div class="wl-row">
                  <el-tag size="small" circle>{{ w.queue_position }}</el-tag>
                  <ScoreAlert :user="w.user" />
                  <el-link type="primary" underline="never" @click="openArchive(w.user)">
                    {{ w.user.name }}
                  </el-link>
                  <span class="dim">{{ w.user.student_id }}</span>
                  <el-tag v-if="w.source === 'party_school'" size="small" effect="plain">党校</el-tag>
                  <el-tooltip v-if="w.leader_willing" content="愿意担任组长">
                    <el-tag size="small" type="warning" effect="plain">愿任</el-tag>
                  </el-tooltip>
                  <span class="wl-ops">
                    <el-popconfirm v-if="w.status === 'waitlisted'"
                        :title="`通知 ${w.user.name} 确认转正？超时未确认名额将顺延`"
                        @confirm="promoteManually(w)">
                      <template #reference>
                        <el-button size="small" link type="primary" :disabled="isOver">转正</el-button>
                      </template>
                    </el-popconfirm>
                  </span>
                </div>
                <div class="wl-row wl-sub dim">
                  <el-tag v-if="w.position_group" size="small" effect="plain" type="warning">
                    {{ w.position_group }}
                  </el-tag>
                  <span>{{ w.position_name || w.shift_name || '待分配' }}</span>
                  <span v-if="w.time_text">{{ w.time_text }}</span>
                  <span v-if="w.user.phone">{{ w.user.phone }}</span>
                </div>
                <el-tag v-if="w.status === 'pending_confirm'" size="small" type="danger"
                        class="wl-sub">
                  待确认 {{ fmtDT(w.confirm_deadline) }} 前
                </el-tag>
              </div>
              <el-empty v-if="!rosterRows('waitlist').length" :image-size="60"
                        :description="rosterEmpty('waitlist')" />
              </div>
            </el-card>
            <!-- 此刻还请着假的人；销了假就不在这里，请假、销假的经过看人员变动。
                 按岗位筛时按本人报的服务岗位筛 -->
            <el-card v-if="act.trainings?.length" shadow="never" class="wl-card">
              <template #header>
                <FoldTitle v-model="rosterOpen.excused"><b>{{ rosterTitle('excused') }}</b></FoldTitle>
              </template>
              <div v-show="rosterShown('excused')">
              <div v-for="x in rosterRows('excused')" :key="x.enrollment_id" class="wl-item">
                <div class="wl-row">
                  <el-link underline="never" @click="openArchive(x.user)">{{ x.user.name }}</el-link>
                  <span class="dim">{{ x.user.student_id }}</span>
                  <el-tag size="small" effect="plain">{{ x.kind_label }}</el-tag>
                  <span>{{ x.shift_name }}</span>
                </div>
                <div class="wl-row wl-sub dim">
                  <span>所在岗位：{{ x.position_name }}</span>
                  <span v-if="x.excused_at">请假于 {{ fmtDT(x.excused_at) }}</span>
                </div>
                <div class="wl-row wl-sub">
                  <span>原因：{{ x.excuse_reason || '—' }}</span>
                </div>
              </div>
              <el-empty v-if="!rosterRows('excused').length" :image-size="60"
                        :description="rosterEmpty('excused')" />
              </div>
            </el-card>
            <el-card v-if="roster.cancelled?.length" shadow="never" class="wl-card">
              <template #header>
                <FoldTitle v-model="rosterOpen.cancelled"><b>退选记录（近20条）</b></FoldTitle>
              </template>
              <div v-show="rosterShown('cancelled')">
              <div v-for="x in rosterRows('cancelled')" :key="x.enrollment_id" class="wl-item">
                <div class="wl-row">
                  <el-link underline="never" @click="openArchive(x.user)">{{ x.user.name }}</el-link>
                  <span class="dim">{{ x.user.student_id }}</span>
                  <el-tag size="small" :type="x.cancel_type === 'locked' ? 'warning' : 'info'"
                          effect="plain">{{ cancelType(x) }}</el-tag>
                </div>
                <div class="wl-row wl-sub dim">
                  <span>{{ x.position_name || x.shift_name || '待分配' }}</span>
                  <span v-if="x.time_text">{{ x.time_text }}</span>
                </div>
                <div v-if="x.cancelled_at" class="wl-row wl-sub dim">
                  <span>{{ fmtDT(x.cancelled_at) }}</span>
                </div>
              </div>
              <el-empty v-if="!rosterRows('cancelled').length" :image-size="60"
                        :description="rosterEmpty('cancelled')" />
              </div>
            </el-card>
          </el-col>
        </el-row>
      </el-tab-pane>

      <!-- ============ 活动资料 ============ -->
      <!-- 补记录的活动没有资料库：活动已经办完，只补名单和时长 -->
      <el-tab-pane v-if="isPublic && !isRecord" label="活动资料" name="library" lazy>
        <ActivityLibrary :activity-id="act.id" staff :post-filter="libraryPost"
                         @changed="loadAll" />
      </el-tab-pane>

      <!-- ============ 签到管理 ============ -->
      <el-tab-pane v-if="isPublic && !isRecord" label="签到管理" name="checkin" lazy>
        <!-- 场次由面板自己选：这一页在盯现场，跟「志愿者管理」那边排人是两件事 -->
        <CheckinPanel v-if="allShifts.length" :activity-id="act.id"
                      :all-shifts="allShifts" :over="isOver"
                      :hours-frozen="hoursFrozen" />
        <el-empty v-else description="请先创建岗位" />
      </el-tab-pane>

      <!-- ============ 志愿服装 ============ -->
      <el-tab-pane v-if="isPublic && !isRecord && act.attire_issued" label="志愿服装" name="attire" lazy>
        <AttirePanel :activity-id="act.id" :title="act.title"
                     :all-shifts="allShifts" />
      </el-tab-pane>

      <!-- ============ 时长管理 ============ -->
      <el-tab-pane v-if="isPublic" name="hours" lazy>
        <template #label>时长管理
          <el-badge v-if="pendingAppeals" :value="pendingAppeals" type="danger" />
        </template>
        <div class="toolbar">
          <!-- 核准之后志愿者陆续确认、提申诉，这一页不刷新看到的就是旧的 -->
          <RefreshBar :load="refreshHours" :at="hoursAt" />
          <el-button type="primary" :disabled="!confirmedCount" @click="doExportHours">
            <el-icon><Download /></el-icon>&nbsp;导出时长记录
          </el-button>
          <!-- 说明文字要能换行：窄屏下 toolbar 的子项不收缩，不给宽度就会被裁掉 -->
          <span class="dim" style="flex:1 1 260px">第一页用于志愿北京时长录入，选择劳务的人和党校同学不在其中，包含身份证号；第二页「劳务」列出有劳务的人和时段，下载留痕</span>
        </div>
        <!-- 报酬方式在这一页直接看、直接改：核准前最后核对的就是它 -->
        <div class="pay-line">
          <span>报酬方式：<b>{{ payModeLabel }}</b></span>
          <span v-if="act.pay_mode === 'position'" class="dim">（可选劳务：{{ payNames.join('、') || '暂无' }}）</span>
          <span v-else-if="act.pay_mode === 'whole'" class="dim pre">劳务备注：{{ act.pay_note }}</span>
          <el-button v-if="act.settings_open || !isOver" size="small" link type="primary"
                     @click="openPayDlg">修改</el-button>
        </div>

        <!-- 时长申诉：出了岔子的那一条才走这里，不是全员自报 -->
        <template v-if="appeals.length">
          <el-divider />
          <div class="toolbar">
            <b>时长申诉</b>
          </div>
          <el-table :data="appeals" size="small" style="margin-top:8px">
            <el-table-column label="志愿者" width="150">
              <template #default="{ row }">
                {{ row.name }}<span class="dim mono"> {{ row.student_id }}</span>
              </template>
            </el-table-column>
            <el-table-column label="原时长 → 申报时长" width="140">
              <template #default="{ row }">
                {{ row.old_hours }}h → <b>{{ row.claimed_hours }}h</b>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="理由" min-width="220" show-overflow-tooltip />
            <el-table-column label="状态" width="110">
              <template #default="{ row }">
                <el-tag size="small" effect="plain"
                        :type="{ pending: 'warning', accepted: 'success',
                                 rejected: 'info' }[row.status]">
                  {{ row.label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="160">
              <template #default="{ row }">
                <template v-if="row.status === 'pending'">
                  <div class="btn-row">
                    <el-button size="small" type="primary" plain :disabled="hoursFrozen"
                               @click="openResolve(row, true)">采纳</el-button>
                    <el-button size="small" plain :disabled="hoursFrozen"
                               @click="openResolve(row, false)">不采纳</el-button>
                  </div>
                </template>
                <span v-else class="dim pre">{{ row.reply || '—' }}</span>
              </template>
            </el-table-column>
          </el-table>
        </template>
        <el-divider />
        <div class="toolbar">
          <span v-if="isRecord" class="dim" style="margin-left:auto">
            时长以「名单导入」为准，改人改数请到那一页
          </span>
          <!-- 三步：① 确认时长（志愿者还看不到）→ ② 核准并通知志愿者 → ③ 提交时长审核。
               当前该做的那一步用实心主色，其余浅色；送审或锁定后不能再改，确认按钮不显示 -->
          <template v-if="!isRecord && !hoursFrozen">
            <el-tooltip :disabled="!!hoursSel.length" content="先在下表勾选志愿者" placement="top">
              <span style="margin-left:auto">
                <el-button type="primary" :plain="hoursStep !== 1" :disabled="!hoursSel.length"
                           @click="confirmSelectedHours">
                  {{ hoursSel.length ? `① 确认选中时长（${hoursSel.length} 人）` : '① 确认选中时长' }}
                </el-button>
              </span>
            </el-tooltip>
            <el-tooltip placement="top"
                        :content="normalUnconfirmed ? '确认正常签退的记录；未签退、自动兜底的请逐条核对后勾选确认'
                                                    : '正常签退的都已确认'">
              <span>
                <el-button type="primary" :plain="hoursStep !== 1" :disabled="!normalUnconfirmed"
                           @click="confirmAllHours">
                  ① 确认正常签退的
                </el-button>
              </span>
            </el-tooltip>
          </template>
          <!-- 核准之后不再整份重核：改了谁的时长核准自动撤销，按钮回到「② 核准」；
               没改动只想延期，就只改截止时间，已确认的人不受打扰 -->
          <el-tooltip v-if="!hoursFrozen && !hoursState.approved_at" :disabled="!approveBlock"
                      :content="approveBlock" placement="top">
            <span>
              <el-button type="primary" :plain="hoursStep !== 2" :disabled="!!approveBlock"
                         @click="openApprove">② 核准并通知志愿者</el-button>
            </span>
          </el-tooltip>
          <template v-if="hoursState.approved_at && !hoursFrozen">
            <el-button type="primary" plain @click="openDeadline">修改确认截止时间</el-button>
            <el-tooltip :disabled="!remindBlock" :content="remindBlock" placement="top">
              <span>
                <el-button type="primary" plain :disabled="!!remindBlock"
                           :loading="remindBusy" @click="doRemind">
                  提醒未确认的人（{{ hoursState.unconfirmed || 0 }}）
                </el-button>
              </span>
            </el-tooltip>
            <el-button type="primary" :plain="hoursStep !== 3"
                       @click="submitLockNow">③ 提交时长审核</el-button>
          </template>
          <!-- 二级团体活动凭盖章材料报批：缺了先说，别等点了才被拦 -->
          <el-alert v-if="hoursState.stamped_missing?.length && !hoursState.locked_at"
                    type="warning" :closable="false" show-icon style="flex:1 1 100%"
                    :title="`二级团体活动须先上传${hoursState.stamped_missing.join('和')}，才能提交时长审核（到点也不会自动提交）。点击「提交时长审核」或到「审核」页签上传`" />
          <el-button v-if="hoursState.locked_at" type="warning" plain
                     @click="openUnlock">申请解锁</el-button>
        </div>

        <!-- 核准之后这一段就是这场活动的账本状态 -->
        <el-alert v-if="hoursState.locked_at" type="success" show-icon :closable="false"
                  :title="`时长已于 ${fmtDT(hoursState.locked_at)} 锁定，${act.status === 'vb_pending' ? '待外联确认' : '活动已完成'}`">
          <div style="line-height:1.6">
            已通过校青协审核，时长不再改动。确需更正请点击「申请解锁」，同样由校青协审批
            <template v-if="act.status === 'vb_pending'">
              <br />志愿北京活动名称已推给{{ vbDept }}，外联在志愿北京核对确认后活动标记为「已完成」。
              <template v-if="hoursState.vb_confirm?.status === 'returned'">
                <br /><b class="pre">外联退回了名称：{{ hoursState.vb_confirm.reply }}</b>——请到
                <el-link type="primary" @click="tab = 'review'">「审核」页签</el-link>修改后重新提交。
              </template>
              <template v-else>
                进度见 <el-link type="primary" @click="tab = 'review'">「审核」页签</el-link>。
              </template>
            </template>
            <template v-if="hoursState.request">
              <br />最近一条{{ hoursState.request.kind_label }}申请：
              {{ hoursState.request.status_label }} · {{ hoursState.request.reason }}
              <span v-if="hoursState.request.reply" class="pre">（意见：{{ hoursState.request.reply }}）</span>
            </template>
          </div>
        </el-alert>
        <el-alert v-else-if="hoursState.lock_pending" type="warning" show-icon
                  :closable="false"
                  title="时长已提交校青协审核，审核期间本页只读">
          <div style="line-height:1.6">
            通过即锁定时长，志愿北京活动名称推给{{ vbDept }}，外联确认后活动标记为「已完成」；驳回后将退回给您，需重新核准后再提交。
            审核进度与历史见 <el-link type="primary" @click="tab = 'review'">「审核」页签</el-link>。
            <template v-if="hoursState.request">
              <br />提交说明：{{ hoursState.request.reason }}
            </template>
          </div>
        </el-alert>
        <el-alert v-else-if="hoursState.approved_at" type="warning" show-icon
                  :closable="false"
                  :title="`已核准，申诉截止 ${fmtDT(hoursState.appeal_deadline)}`">
          <div style="line-height:1.6">
            志愿者已收到时长通知，将于截止前确认或提出申诉，超时未确认自动按「无误 + 志愿时长」处理。
            截止时没有申诉将自动提交校青协审核，<b>有申诉就不会自动提交</b>——处理完申诉后可直接提交时长审核。
            <br />此期间手动增减时长、删除手动时长或修改核定数将<b>撤销核准</b>，并清除该志愿者选择的劳务方式，修改后需重新核准；处理申诉不撤销核准。
            <template v-if="hoursState.pending_appeals">
              <br />当前有 <b>{{ hoursState.pending_appeals }}</b> 条申诉待处理
            </template>
            <template v-if="hoursState.request?.kind === 'lock'
                            && hoursState.request.status === 'rejected'">
              <br />上次审核未通过：<span class="pre">{{ hoursState.request.reply }}</span>——改完重新核准再提交一次。
            </template>
          </div>
        </el-alert>
        <el-alert v-else type="info" show-icon :closable="false"
                  title="时长未核准，志愿者无法查看确认"
                  description="先确认时长、核对无误，再点击「核准并通知志愿者」，志愿者将收到时长通知" />
        <!-- 手机上这张表有八列，横滑着改时长没法用：改成卡片，
             时长输入框和明细放在卡片正文里，勾选走卡片自己的多选 -->
        <DataCards v-if="narrow && hours.length" :rows="hoursSorted" v-loading="hoursLoading"
                   title-key="user.name" row-key="user.id" style="margin-top:12px"
                   :selectable="!hoursFrozen" @selection-change="onHoursSelect"
                   :fields="[{ key: 'user.student_id', label: '学号' },
                             { key: 'user.college', label: '学院' }]">
          <template #extra="{ row }">
            <el-tag v-if="row.party_school" size="small" effect="plain">党校</el-tag>
            <el-tag v-if="row.pending" size="small" type="warning" effect="plain">待签退</el-tag>
            <!-- 确认过就算核对完了：不再标红，只留「自动兜底」说明时长怎么来的 -->
            <el-tag v-else-if="row.auto_checkout" size="small"
                    :type="row.confirmed ? 'info' : 'danger'" effect="plain">
              {{ row.confirmed ? '自动兜底' : '待核·自动兜底' }}
            </el-tag>
            <el-tag :type="row.confirmed ? 'success' : 'info'"
                    :effect="row.confirmed ? 'light' : 'plain'" size="small">
              {{ row.confirmed ? '已确认' : '待确认' }}
            </el-tag>
          </template>
          <template #body="{ row }">
            <div class="mh-row">
              <span class="dim">时长</span>
              <!-- 只读：这个数是从签到签退算出来的，当场改一个数字既没有依据、
                   也会在下次重算时被覆盖。要动账去下面的「手动加/扣」 -->
              <b>{{ row.hours }}h</b>
            </div>
            <div v-if="hoursState.approved_at" class="mh-row">
              <span class="dim">本人表态</span><VolunteerSide :row="row" />
            </div>
            <HoursParts :parts="row.parts" removable :anchorable="payByPosition && !hoursFrozen"
                        @remove="p => delManualPart(row, p)" @anchor="p => openAnchor(row, p)" />
          </template>
        </DataCards>
        <div v-else-if="hours.length" class="scroll-x">
        <el-table :data="hoursSorted" size="small" style="margin-top:12px;min-width:660px"
                  v-loading="hoursLoading" max-height="360" @selection-change="onHoursSelect">
          <el-table-column type="selection" width="40" :selectable="() => !hoursFrozen" />
          <el-table-column type="expand" width="30">
            <template #default="{row}">
              <HoursParts :parts="row.parts" removable
                          :anchorable="payByPosition && !hoursFrozen"
                          @remove="p => delManualPart(row, p)" @anchor="p => openAnchor(row, p)" />
            </template>
          </el-table-column>
          <el-table-column label="姓名" width="110">
              <template #default="{row}">
                {{ row.user.name }}
                <!-- 党校同学的时长不进导出表，核准时一眼看得出来 -->
                <el-tag v-if="row.party_school" size="small" effect="plain"
                        style="margin-left:4px">党校</el-tag>
              </template>
            </el-table-column>
          <el-table-column prop="user.student_id" label="学号" width="110" />
          <el-table-column prop="user.college" label="学院" width="130" />
          <!-- 只读：这个数是从签到签退算出来的，当场改一个数字既没有依据、
               也会在下次重算时被覆盖。要动账去下面的「手动加/扣」 -->
          <el-table-column label="时长(h)" width="100">
            <template #default="{row}"><b>{{ row.hours }}</b></template>
          </el-table-column>
          <el-table-column label="标记" width="150">
            <template #default="{row}">
              <el-tooltip v-if="row.pending" content="未签退，签到码还开着，暂按当前时间估算">
                <el-tag size="small" type="warning" effect="plain">待签退</el-tag>
              </el-tooltip>
              <el-tooltip v-else-if="row.auto_checkout"
                          content="签到码已过期或关闭时仍未签退，已按服务结束时间自动计算">
                <!-- 确认过就算核对完了：不再标红，只留「自动兜底」说明时长怎么来的 -->
                <el-tag size="small" :type="row.confirmed ? 'info' : 'danger'" effect="plain">
                  {{ row.confirmed ? '自动兜底' : '待核·自动兜底' }}
                </el-tag>
              </el-tooltip>
              <span v-else class="dim">正常签退</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="120">
            <template #default="{row}">
              <el-tag v-if="row.confirmed" type="success" effect="light">已确认</el-tag>
              <el-tag v-else effect="info">待确认</el-tag>
            </template>
          </el-table-column>
          <el-table-column v-if="hoursState.approved_at" label="本人表态" width="170">
            <template #default="{row}"><VolunteerSide :row="row" /></template>
          </el-table-column>
        </el-table>
        </div>

        <!-- 手动添加时长（补记录活动的名单与时长都在「名单导入」里改） -->
        <div v-if="!isRecord" class="section-title" style="margin-top:16px">
          <FoldTitle v-model="rosterOpen.manualHours">手动加 / 扣时长（签到漏扫、中途离场等情况）</FoldTitle>
        </div>
        <el-card v-if="!isRecord" v-show="rosterShown('manualHours')" shadow="never">
          <div class="toolbar" style="align-items:flex-start">
            <el-select v-model="mh.userIds" multiple filterable collapse-tags
                       collapse-tags-tooltip placeholder="选择志愿者（可多选）"
                       :disabled="hoursFrozen" style="width:300px;max-width:100%">
              <el-option v-for="v in rosterOptions" :key="v.student_id"
                         :value="v.student_id"
                         :label="`${v.name}（${v.student_id}）· ${v.where}`" />
            </el-select>
            <el-radio-group v-model="mh.sign" :disabled="hoursFrozen">
              <el-radio-button value="add">加</el-radio-button>
              <el-radio-button value="deduct">扣</el-radio-button>
            </el-radio-group>
            <el-input-number v-model="mh.hours" :min="0.5" :step="0.5"
                             :disabled="hoursFrozen" style="width:120px" />
            <!-- 服务日期：这一段时长对应的服务发生在哪一天，不是今天录的日期 -->
            <el-date-picker v-model="mh.date" type="date" value-format="YYYY-MM-DD"
                            placeholder="服务日期" :disabled="hoursFrozen"
                            style="width:150px" />
            <el-input v-model="mh.note" placeholder="备注（必填，写明为什么）"
                      :disabled="hoursFrozen" style="width:220px" />
          </div>
          <!-- 按岗位分别选择：这段时长计入哪个岗位，就跟着志愿者在那个岗位的选择走 -->
          <div v-if="payByPosition" class="toolbar" style="align-items:flex-start;margin-top:8px">
            <span>计入岗位</span>
            <el-select v-model="mh.unit" :disabled="hoursFrozen" style="width:300px;max-width:100%">
              <el-option v-if="mh.sign === 'add'" value="" label="不计入具体岗位" />
              <el-option v-for="u in mhUnits" :key="u.key" :value="u.key" :label="u.label" />
            </el-select>
            <template v-if="mh.sign === 'add' && !mh.unit">
              <el-checkbox v-model="mh.pay_optional" :disabled="hoursFrozen">可选劳务</el-checkbox>
              <el-input v-if="mh.pay_optional" v-model="mh.pay_note" maxlength="256"
                        :disabled="hoursFrozen" placeholder="劳务备注：标准与发放方式"
                        style="width:220px" />
            </template>
          </div>
          <div class="toolbar" style="margin-top:8px">
            <el-button type="primary"
                       :disabled="hoursFrozen || !mh.userIds.length || !mh.note.trim()
                                  || !mh.date"
                       @click="addManualHours">
              {{ mh.sign === 'deduct' ? '批量扣减' : '批量添加' }}{{ mh.userIds.length ? `（${mh.userIds.length} 人）` : '' }}
            </el-button>
          </div>
          <div v-if="payByPosition && mh.sign === 'deduct'" class="dim">
            扣减须选择岗位，按该志愿者在该岗位所选的报酬方式扣减。
          </div>
          <div v-else-if="act.pay_mode === 'whole'" class="dim">
            本活动为整场统一选择，手动增减的时长随志愿者所选报酬方式记为志愿时长或按劳务计。
          </div>
          <div class="dim">
            只列这场活动已确认报名的志愿者；未报名的人员请在时长补录活动中补录。
          </div>
          <div class="dim">
            计入该志愿者在本次活动中的总时长，展开其在表格中的明细即可看到该时段，
            删除也在其中操作。本人只会收到一条核准通知、只显示一笔记录。
          </div>
        </el-card>
      </el-tab-pane>

      <!-- ============ 管理者 ============ -->
      <el-tab-pane v-if="isPublic && !isRecord" label="签收情况" name="acks" lazy>
        <div class="toolbar">
          <RefreshBar :load="loadBatches" :at="ackAt" />
        </div>
        <div class="dim" style="margin-bottom:12px">
          只列要求签收的通知。签收 = 本人点过「我已知悉」。
        </div>
        <el-empty v-if="!ackBatches.length"
                  description="暂无要求签收的通知。发送通知时勾选「要求签收」即可" />
        <el-card v-for="b in ackBatches" :key="b.batch_id" shadow="never"
                 style="margin-bottom:12px">
          <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
            <b>{{ b.title }}</b>
            <span class="dim">{{ fmtDT(b.created_at) }}</span>
            <el-tag size="small" :type="b.acked === b.total ? 'success' : 'warning'">
              已签收 {{ b.acked }}/{{ b.total }}
            </el-tag>
            <span v-if="b.reminded" class="dim">
              已催办 {{ b.reminded }} 次 · 最近 {{ fmtDT(b.last_remind_at) }}
            </span>
            <el-button v-if="b.acked < b.total" size="small" type="primary" plain
                       style="margin-left:auto" @click="remindBatch(b)">
              一键提醒未签收（{{ b.total - b.acked }} 人）
            </el-button>
          </div>
          <el-progress :percentage="Math.round(b.acked / b.total * 100)"
                       :status="b.acked === b.total ? 'success' : undefined"
                       style="margin-top:12px" />
          <div v-if="b.pending.length" style="margin-top:12px">
            <span class="dim">未签收：</span>
            <el-tag v-for="p in b.pending" :key="p.student_id" size="small"
                    type="info" effect="plain" style="margin:4px 4px 4px 0">
              {{ p.name }}（{{ p.student_id }}）
            </el-tag>
          </div>
        </el-card>
      </el-tab-pane>

      <!-- ============ 审核：立项、时长、志愿北京外联确认三道审核的进度与材料 ============ -->
      <el-tab-pane label="审核" name="review" lazy>
        <ReviewPanel :activity-id="activityId" :act="act" @status-changed="loadAll" />
      </el-tab-pane>

      <el-tab-pane label="管理者" name="managers" lazy>
        <el-alert type="info" :closable="false">
          一个活动可由多人共同管理：创建者自动成为管理者，管理者之间权限相同，
          管理者须具有<b>活动发起方/青协</b>身份。
        </el-alert>
        <el-card shadow="never">
          <div class="toolbar">
            <!-- 常加的就那几个人：会长团、部长、自己手下的骨干与成员，空着时列这几组。
                 名单里没有的直接敲学工号；只记得名字就输姓名，下面列出匹配的人（带学号，
                 重名也分得清），选中再添加。 -->
            <!-- 输学号时允许直接当学号用；输姓名时不许，只能从候选里选人 -->
            <el-select v-model="newMgrSid" filterable remote
                       :allow-create="mgrQuery === '' || mgrIsSid"
                       default-first-option
                       placeholder="选择、输入学工号/教工号，或输入姓名搜索"
                       style="width:300px"
                       :remote-method="searchManagerCandidates" :loading="mgrSearching"
                       :no-data-text="mgrNoData"
                       @change="onMgrPicked"
                       @visible-change="onMgrVisible">
              <el-option-group v-for="g in mgrCandidates" :key="g.label" :label="g.label">
                <el-option v-for="u in g.users" :key="u.id" :value="u.student_id"
                           :label="`${u.name}（${u.student_id}）${u.post_label}`" />
              </el-option-group>
            </el-select>
            <el-button type="primary" @click="addManager">添加管理者</el-button>
          </div>
          <DataCards v-if="narrow" :rows="managers" title-key="name"
                     :fields="[{ key: 'student_id', label: '学号' },
                               { key: 'college', label: '单位' },
                               { key: 'role_label', label: '身份' }]">
            <template #extra="{ row }">
              <el-tag v-if="row.is_creator" size="small" type="warning" effect="plain">创建者</el-tag>
            </template>
            <template #body="{ row }">
              <el-select :model-value="row.duties" multiple collapse-tags size="small"
                         style="width:100%" placeholder="接收全部通知"
                         @update:model-value="v => saveDuties(row, v)">
                <el-option v-for="(label, key) in dutyOptions" :key="key"
                           :value="key" :label="label" />
              </el-select>
            </template>
            <template #actions="{ row }">
              <el-popconfirm v-if="!row.is_creator && row.id !== auth.user.id"
                             title="移除管理权限？" @confirm="removeManager(row)">
                <template #reference>
                  <el-button size="small" link type="danger">移除</el-button>
                </template>
              </el-popconfirm>
              <span v-else class="dim">{{ row.is_creator ? '创建者不可被移除' : '不能移除自己' }}</span>
            </template>
          </DataCards>
          <el-table v-else :data="managers" size="small">
            <el-table-column prop="name" label="姓名" width="100" />
            <el-table-column prop="student_id" label="学号" width="120" />
            <el-table-column prop="role_label" label="身份" min-width="140" />
            <el-table-column label="角色" width="110">
              <template #default="{row}">
                <el-tag v-if="row.is_creator" size="small" type="warning" effect="light">创建者</el-tag>
                <el-tag v-else size="small" effect="plain">管理者</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="通知分工" min-width="240">
              <template #default="{row}">
                <el-select :model-value="row.duties" multiple collapse-tags
                           size="small" style="width:100%" placeholder="接收全部通知"
                           @update:model-value="v => saveDuties(row, v)">
                  <el-option v-for="(label, key) in dutyOptions" :key="key"
                             :value="key" :label="label" />
                </el-select>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="100">
              <template #default="{row}">
                <el-popconfirm v-if="!row.is_creator && row.id !== auth.user?.id"
                               title="移除该管理者的管理权限？"
                               @confirm="removeManager(row)">
                  <template #reference>
                    <el-button size="small" link type="danger">移除</el-button>
                  </template>
                </el-popconfirm>
                <span v-else-if="row.is_creator" class="dim">—</span>
                <el-tooltip v-else content="不能移除自己的管理权限，可由其他管理者操作">
                  <span class="dim">自己</span>
                </el-tooltip>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>

      <!-- ============ 变更记录 ============ -->
      <el-tab-pane label="变更记录" name="logs" lazy>
        <div v-loading="logsLoading">
        <el-timeline v-if="logs.length">
          <el-timeline-item v-for="l in logs" :key="l.id" placement="top"
                            :timestamp="fmtDT(l.created_at)"
                            :type="l.action === 'delete' ? 'danger' : 'primary'">
            <b>{{ l.actor_name }}</b>
            <el-tag size="small" effect="plain" style="margin:0 8px">{{ l.action_label }}</el-tag>
            <span>{{ l.summary }}</span>
            <AuditChanges :changes="l.changes" strong line-style="margin-top:4px" />
          </el-timeline-item>
        </el-timeline>
        <el-empty v-else description="暂无操作记录" />
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 培训 / 彩排：挂在整个活动上 -->
    <!-- 看全部岗位时点一键分配 / 导入排班，活动里不止一批统一分配：先选批次。
         选项直接是按钮，导入时点它就打开选文件框 -->
    <el-dialog v-model="assignPickDlg.visible" width="480"
               :title="assignPickDlg.mode === 'import' ? '导入哪一批的排班' : '为哪一批分配岗位'">
      <div class="assign-pick">
        <el-button v-for="g in assignShifts" :key="g.id" class="assign-pick-item"
                   @click="pickAssign(g, assignPickDlg.mode)">
          <span class="assign-pick-name">{{ g.name }}</span>
          <span class="dim">{{ g.time_text }}</span>
          <el-tag size="small" effect="plain" style="margin-left:auto"
                  :type="g.unassigned_count ? 'warning' : 'info'">
            {{ g.unassigned_count ? `${g.unassigned_count} 人待分配` : '无人待分配' }}
          </el-tag>
        </el-button>
      </div>
    </el-dialog>

    <el-dialog v-model="attDlg.visible"
               :title="(attDlg.editing ? '编辑' : '添加') + '培训 / 彩排'" width="620"
               :before-close="guardAttached" @opened="guardAttached.snap">
      <el-alert v-if="finishedEdit" type="info" :closable="false" show-icon
                title="活动已结束，仅可修改时段、时长认定、可选劳务和说明文字" />
      <p class="dim">
        与需培训岗位绑定报名，可以圈好几条岗位，有独立的签到码与时长。
      </p>
      <el-form label-width="100px">
        <el-form-item label="类型" required>
          <el-radio-group v-model="attForm.kind" :disabled="finishedEdit">
            <el-radio-button value="training">培训</el-radio-button>
            <el-radio-button value="rehearsal">彩排</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="名称" required>
          <el-input v-model="attForm.name" placeholder="如：集中培训" />
        </el-form-item>
        <el-form-item label="服务时段" required>
          <PeriodEditor v-model="attForm.periods" />
        </el-form-item>
        <el-form-item label="地点">
          <el-input v-model="attForm.location" placeholder="如：明德楼 0201 、线上等（留空则用活动地点）" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="attForm.note" placeholder="如：请自带笔记本；会议链接活动前一天发群里" />
        </el-form-item>
        <el-form-item label="需参与岗位">
          <div style="width:100%">
            <el-select v-model="attForm.applies_to_positions" multiple collapse-tags
                       collapse-tags-tooltip placeholder="留空 = 本活动所有报上名的人"
                       :disabled="finishedEdit" style="width:100%">
              <el-option-group v-if="posts.length" label="岗位">
                <el-option v-for="x in posts" :key="x.p.id" :value="x.p.id"
                           :label="`${x.p.name}（${x.p.shift.time_text}）`" />
              </el-option-group>
              <el-option-group v-for="g in assignShifts" :key="g.id"
                               :label="`报名后统一分配：${g.name}（${g.time_text}）`">
                <el-option v-for="p in g.positions" :key="p.id" :value="p.id"
                           :label="p.display_name" />
              </el-option-group>
            </el-select>
            <div v-if="roles.length" class="att-quick">
              <span class="dim">按岗位勾上同名岗位的所有时段：</span>
              <el-check-tag v-for="r in roles" :key="r.name" :checked="roleChecked(r)"
                            @change="toggleRole(r)">{{ r.name }}</el-check-tag>
            </div>
          </div>
        </el-form-item>
        <el-form-item label="时长认定">
          <el-radio-group v-model="attForm.hours_mode">
            <el-radio value="checkin">扫码计时</el-radio>
            <el-radio value="fixed">固定计时</el-radio>
            <el-radio value="none">不计时长</el-radio>
          </el-radio-group>
          <div class="dim" style="width:100%">
            {{ HOURS_HINT[attForm.hours_mode] }}
          </div>
        </el-form-item>
        <el-form-item v-if="payByPosition" label="报酬方式">
          <el-checkbox v-model="attForm.pay_optional">
            {{ attForm.kind === 'training' ? '本培训可选劳务' : '本彩排可选劳务' }}
          </el-checkbox>
          <div class="dim">按需勾选。若勾选，志愿者确认时长时选择报酬方式，劳务与志愿时长二选一</div>
        </el-form-item>
        <el-form-item v-if="payByPosition && attForm.pay_optional" label="劳务备注" required>
          <el-input v-model="attForm.pay_note" maxlength="256" show-word-limit
                    placeholder="标准与发放方式：如 50 元/次，活动后一周内发放" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="attDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="attDlg.busy" @click="saveAttached">保存</el-button>
      </template>
    </el-dialog>

    <!-- 核准时长：定下账、通知本人，并给一段申诉时间 -->
    <el-dialog v-model="approveDlg.visible" title="核准并通知志愿者" width="480"
               :before-close="guardApprove" @opened="guardApprove.snap">
      <p class="dim">
        核准之后，志愿者将会收到确认通知，截止前确认无误或提出申诉。截止后若无申诉，系统自动提交校青协审核（须先在「审核」页签填写志愿北京活动名称）；通过即锁定时长，{{ vbDept }}确认志愿北京后活动标记为「已完成」。
      </p>
      <el-form label-width="100px">
        <el-form-item label="申诉截止" required>
          <DateTimeField v-model="approveDlg.deadline" :default-time="DAY_END" />
          <div class="dim">超时将默认无异议 + 选择志愿时长</div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="approveDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="approveDlg.busy" @click="doApprove">
          核准并通知
        </el-button>
      </template>
    </el-dialog>

    <!-- 核准之后改确认截止时间：只改时间，新时间通知还没确认、也没在申诉的人 -->
    <el-dialog v-model="deadlineDlg.visible" title="修改确认截止时间" width="480"
               :before-close="guardDeadline" @opened="guardDeadline.snap">
      <p class="dim">修改后，将向尚未确认时长且没有待处理申诉的志愿者发送通知；已确认的志愿者不受影响。</p>
      <el-form label-width="112px">
        <el-form-item label="确认截止时间" required>
          <DateTimeField v-model="deadlineDlg.deadline" :default-time="DAY_END" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="deadlineDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="deadlineDlg.busy" @click="doDeadline">
          保存并通知
        </el-button>
      </template>
    </el-dialog>

    <!-- 提交时长审核：一并填志愿北京活动名称，锁定后推给志愿北京对接部门核对 -->
    <el-dialog v-model="lockDlg.visible" title="提交时长审核" width="520"
               :before-close="guardLock" @opened="guardLock.snap">
      <p v-if="lockDlg.early" class="dim">
        申诉期尚未结束（截止 {{ fmtDT(hoursState.appeal_deadline) }}）。现在提交，尚未确认时长的志愿者将无法再提出申诉；
        截止时如无申诉，系统将自动提交，无需手动操作。
      </p>
      <p v-if="hoursState.pending_appeals" class="dim">还有 {{ hoursState.pending_appeals }} 条申诉没处理。</p>
      <p class="dim">
        提交后时长冻结、不能再改，等校青协审核；通过即锁定时长，志愿北京活动名称推给{{ vbDept }}，
        外联确认后活动标记为「已完成」；驳回后将退回给您修改。
      </p>
      <el-form label-position="top">
        <!-- 二级团体活动的盖章材料就地上传，不用再去「审核」页签找 -->
        <el-form-item v-if="lockFiles?.external" label="盖章材料（PDF 或图片，多页的请合成一个 PDF）"
                      required>
          <div style="width:100%">
            <ProjectFileSlot v-for="s in STAMPED_SLOTS" :key="s.kind" :activity-id="activityId"
                             :kind="s.kind" :label="s.label" :file="lockFiles[s.kind]"
                             :can-upload="lockFiles[`can_upload_${s.kind}`]"
                             :block="lockFiles[`${s.kind}_block`]"
                             :exts="lockFiles[`${s.kind}_exts`]"
                             :template="templates[s.template]"
                             :required="!lockFiles[s.kind]" @changed="onLockFileChanged" />
          </div>
        </el-form-item>
        <el-form-item label="志愿北京上的活动名称（至少一个）" required>
          <VbNamesInput v-model="lockDlg.names" />
        </el-form-item>
        <el-form-item label="说明（选填）">
          <el-input v-model="lockDlg.note" maxlength="200" placeholder="给审核人看的一句话" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="lockDlg.visible = false">取消</el-button>
        <el-button type="warning" :loading="lockDlg.busy" @click="doSubmitLock">
          {{ lockDlg.early ? '仍然提交' : '提交' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 报名问卷：题目不常改，收进弹窗，页签上只留一个按钮 -->
    <el-dialog v-model="formDlg" title="报名问卷" width="760"
               :before-close="closeFormDlg">
      <FormBuilder ref="formBuilder" :key="`${act.status}-${formLocked}`" :activity-id="act.id"
                   :editable="!formLocked"
                   :screened="act.recruit_mode === 'screened'"
                   @count="n => formCount = n" />
    </el-dialog>

    <!-- 提交审批 -->
    <el-dialog v-model="submitDlg.visible" title="提交校青协审批" width="500"
               :before-close="guardSubmit" @opened="guardSubmit.snap">
      <el-form label-width="88px">
        <el-form-item label="审批部门" required>
          <!-- label 只放短的那截：选中后它显示在输入框里，塞进备注就只剩省略号。
               备注改在下拉的 slot 里单独一行——有的部门备注是好几行字，手机上
               必须能换行，不然会把下拉撑破，右边直接看不见 -->
          <el-select v-model="submitDlg.deptId" placeholder="选择归属部门"
                     popper-class="dept-popper" style="width:100%">
            <el-option value="council" label="会长团（内部活动，不归部门）">
              <div class="dept-opt">
                <div>会长团 <span class="dim">内部活动，不归部门</span></div>
                <div class="dept-opt-note">
                  待办通知只发会长，其他会长团成员也能审批；不收立项书、结项书。
                </div>
              </div>
            </el-option>
            <el-option v-for="d in depts" :key="d.id" :value="d.id" :disabled="!d.has_head"
                       :label="d.name + (d.head_name ? `（部长 ${d.head_name}）` : '（未设部长）')">
              <div class="dept-opt">
                <div>
                  {{ d.name }}
                  <span class="dim">
                    {{ d.head_name ? `部长 ${d.head_name}` : '未设部长' }}
                  </span>
                </div>
                <div v-if="d.note" class="dept-opt-note">{{ d.note }}</div>
              </div>
            </el-option>
          </el-select>
        </el-form-item>
        <!-- 归口二级团体活动的部门要带立项书，在这里就能传 -->
        <el-form-item v-if="submitExternal" label="立项书" required>
          <ProjectFileSlot v-if="submitFiles" :activity-id="activityId" kind="proposal"
                           label="立项书" :file="submitFiles.proposal"
                           :can-upload="submitFiles.can_upload_proposal"
                           :block="submitFiles.proposal_block"
                           :exts="submitFiles.proposal_exts" :template="templates.proposal"
                           :required="!submitFiles.proposal" @changed="loadSubmitFiles" />
        </el-form-item>
        <el-alert v-if="screened && !formCount" type="warning" :closable="false"
                  title="尚未设置报名问卷"
                  description="报名后筛选的活动，未设置问卷时筛选仅能查看志愿者档案。如需设置，请先取消并前往「岗位设置」页签；如无需设置，可直接提交。" />
        <el-form-item label="补充说明">
          <el-input v-model="submitDlg.note" type="textarea" :rows="2"
                    placeholder="选填" />
        </el-form-item>
        <!-- 补记录活动审批通过后直接「已结束」，不经过发布，这一项对它没有作用 -->
        <el-form-item v-if="!isRecord" label="发布方式">
          <div style="width:100%">
            <el-radio-group v-model="submitDlg.publishMode">
              <el-radio value="auto">通过后立即发布</el-radio>
              <el-radio value="scheduled">定时发布</el-radio>
              <el-radio value="manual">通过后手动发布</el-radio>
            </el-radio-group>
            <DateTimeField v-if="submitDlg.publishMode === 'scheduled'"
                           v-model="submitDlg.publishAt" placeholder="选择发布时间" />
            <div class="dim">
              发布只是在活动广场面向志愿者公开，开放报名仍由「报名开始时间」决定。
            </div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="submitDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="submitDlg.busy" @click="doSubmit">提交</el-button>
      </template>
    </el-dialog>

    <!-- 定时发布：到点由系统发布，和点「立即发布」效果一样 -->
    <el-dialog v-model="scheduleDlg.visible" :title="act?.publish_at ? '修改发布时间' : '定时发布'"
               width="460" append-to-body>
      <el-form label-width="110px">
        <el-form-item label="发布时间" required>
          <DateTimeField v-model="scheduleDlg.at" placeholder="选择发布时间" />
        </el-form-item>
      </el-form>
      <div class="dim">发布只是在活动广场面向志愿者公开，开放报名仍由「报名开始时间」决定。</div>
      <template #footer>
        <el-button @click="scheduleDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="scheduleDlg.busy" @click="saveSchedule">确定</el-button>
      </template>
    </el-dialog>

    <!-- 恢复招募：必须重设截止时间，否则定时任务下一分钟又给截了 -->
    <el-dialog v-model="reopenDlg.visible" title="恢复招募" width="460"
               :before-close="guardReopen" @opened="guardReopen.snap">
      <p class="dim">
        重新开放报名，并延后报名截止时间。<b>必须填新的截止时间</b>。
      </p>
      <el-form label-width="110px">
        <el-form-item label="截止时间" required>
          <DateTimeField v-model="reopenDlg.regEnd" :default-time="DAY_END"
                         placeholder="晚于当前时间，且不晚于最晚开始的岗位" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reopenDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="reopenDlg.busy" @click="doReopen">恢复招募</el-button>
      </template>
    </el-dialog>

    <!-- 处理时长申诉 -->
    <el-dialog v-model="resolveDlg.visible"
               :title="resolveDlg.accept ? '采纳申诉' : '不采纳申诉'" width="480"
               :before-close="guardResolve" @opened="guardResolve.snap">
      <p class="dim">
        {{ resolveDlg.row?.name }}：{{ resolveDlg.row?.old_hours }}h →
        申报 {{ resolveDlg.row?.claimed_hours }}h<br />
        理由：{{ resolveDlg.row?.reason }}
      </p>
      <el-form label-width="88px">
        <el-form-item v-if="resolveDlg.accept" label="改为">
          <el-input-number v-model="resolveDlg.hours" :min="0.5" :max="24" :step="0.5" />
          <span class="dim" style="margin-left:12px">小时</span>
        </el-form-item>
        <!-- 采纳的理由就是这笔调整的备注（明细里写「申诉改判：理由」），整句要放得下 -->
        <el-form-item label="理由" required>
          <el-input v-model="resolveDlg.reply" type="textarea" :rows="2"
                    :maxlength="resolveDlg.accept ? 100 : 500" show-word-limit
                    :placeholder="resolveDlg.accept ? '必填，将作为本次调整的备注发送给本人'
                                                    : '必填，将发送给本人'" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="resolveDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="resolveDlg.busy" @click="doResolve">
          确认{{ resolveDlg.accept ? '采纳' : '不采纳' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 活动招募：文案与二维码在一处，发群、贴海报都从这里拿 -->
    <el-dialog v-model="posterDlg.visible" title="活动招募" width="760">
      <div class="recruit">
        <div class="recruit-text">
          <el-input v-model="posterDlg.text" type="textarea" :rows="16" readonly />
          <el-button type="primary" style="margin-top:12px" @click="copyPoster">
            复制文案
          </el-button>
        </div>
        <div class="recruit-qr">
          <img :src="`/api/activities/${activityId}/qr.svg?base=${qrBase()}`"
               width="200" height="200" alt="活动二维码" />
          <div class="dim">扫码直达活动详情页</div>
          <!-- 文案里写的是「扫描下方二维码」：发群时要配这张图 -->
          <el-button size="small" style="margin-top:8px" @click="downloadQrPng">
            下载二维码图片
          </el-button>
          <el-input size="small" readonly :model-value="shareUrl" style="margin-top:8px">
            <template #append><el-button @click="copyShare">复制链接</el-button></template>
          </el-input>
        </div>
      </div>
      <template #footer>
        <el-button @click="posterDlg.visible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 岗位对话框，三种用法：
         kind='post'   报名即选岗位，岗位连它的服务时段一起填；
         kind='assign' 报名后统一分配的一批，只填时段和总名额，岗位截止后再往里加；
         kind='slot'   统一分配下的一个分配岗位，时段是整批的，不在这里填。
         新建时 post 与 assign 在顶部切换，同一个弹窗里换字段，填过的公共字段带过去 -->
    <el-dialog v-model="positionDlg.visible" :title="positionTitle" width="620"
               :before-close="guardPosition" @opened="guardPosition.snap">
      <el-alert v-if="finishedEdit" type="info" :closable="false" show-icon
                title="活动已结束，仅可修改时段、时长认定、可选劳务和说明文字" />
      <el-form label-width="100px">
        <el-form-item v-if="(isPost || isAssign) && !positionDlg.editing" label="类型">
          <el-radio-group :model-value="isAssign ? 'assign' : 'pick'" @change="switchKind">
            <el-radio value="pick">报名即选岗位</el-radio>
            <el-radio value="assign">报名后统一分配</el-radio>
          </el-radio-group>
          <div v-if="isAssign" class="dim">
            志愿者报名只选时间，报名截止后由您在「志愿者管理」中分配具体岗位，分配完成后可开放选岗。
            分好的岗位建完后在表里这一行点击「添加岗位」。
          </div>
        </el-form-item>
        <template v-if="isAssign">
          <el-form-item label="名称" required>
            <el-input v-model="groupForm.name" maxlength="128" placeholder="如：会场服务" />
          </el-form-item>
          <el-alert type="info" :closable="false">
            这里只填<b>服务时间</b>。培训、彩排等用下面的「添加培训/彩排」单独添加。
          </el-alert>
          <el-form-item label="服务时段" required>
            <PeriodEditor v-model="groupForm.periods" :tip="ASSIGN_PERIOD_TIP" />
          </el-form-item>
          <el-form-item label="招募人数" required>
            <el-input-number v-model="groupForm.capacity" :min="1" :disabled="finishedEdit" />
            <span class="dim" style="margin-left:12px">这批一共招多少人，分岗位时再分配到各岗位</span>
          </el-form-item>
          <el-form-item label="候补名额">
            <el-input-number v-model="groupForm.waitlist_quota" :min="0" :disabled="finishedEdit" />
            <span class="dim" style="margin-left:12px">0 = 不设候补</span>
          </el-form-item>
          <el-form-item label="条件要求">
            <div class="two-col">
              <el-select v-model="groupForm.campusReq" multiple clearable collapse-tags
                         :disabled="finishedEdit" placeholder="校区（不限）">
                <el-option v-for="c in campuses" :key="c" :value="c" :label="c" />
              </el-select>
              <el-select v-model="groupForm.stageReq" multiple clearable collapse-tags
                         :disabled="finishedEdit" placeholder="学段（不限）">
                <el-option v-for="s in stages" :key="s" :value="s" :label="s" />
              </el-select>
            </div>
            <div class="dim">报名时暂无岗位可选，仅能在此层级筛选；性别、学院等与分工相关的条件在岗位中设置</div>
          </el-form-item>
          <div class="more-head" data-test="more-head" role="button" tabindex="0"
               @click="moreOpen = !moreOpen" @keydown.enter.prevent="moreOpen = !moreOpen">
            <span class="more-title">{{ moreTitle }}</span>
            <span class="more-toggle">{{ moreOpen ? '收起' : '展开' }}</span>
          </div>
          <div v-show="moreOpen">
            <el-form-item label="确认名单" class="fi-lock">
              <span class="dim" style="margin-right:8px">开场前</span>
              <el-input-number v-model="groupForm.lock_hours" :min="0" :max="rules.lock_hours_max"
                               :disabled="finishedEdit" />
              <span class="dim" style="margin-left:8px">小时自动确认名单</span>
              <div class="dim" style="margin-top:4px">
                确认名单后仍接受报名，候补照常自动转正；此后退出岗位的志愿者会被记录一次。
                上限 {{ rules.lock_hours_max }} 小时，0 = 不自动确认，可随时在岗位设置里手动确认或取消确认。
              </div>
            </el-form-item>
            <el-form-item label="时间灵活">
              <el-checkbox v-model="groupForm.flexible_time" :disabled="finishedEdit">
                时间灵活 / 待定（可多次签到）
              </el-checkbox>
              <div class="dim">
                适用于长期招募、具体服务时间报名后协商：每开一张新签到码，志愿者可以再签到、签退一次，
                时长按每次签到签退累加；某次没签退的，按那张码的截止时间记并待核。
              </div>
            </el-form-item>
            <el-form-item label="时长认定">
              <el-radio-group v-model="groupForm.hours_mode">
                <el-radio value="checkin">扫码计时</el-radio>
                <el-radio value="fixed" :disabled="groupForm.flexible_time">固定计时</el-radio>
                <el-radio value="none">不计时长</el-radio>
              </el-radio-group>
              <div class="dim" style="width:100%">{{ HOURS_HINT[groupForm.hours_mode] }}这一批分好的各岗位都按这一项记。</div>
              <el-alert v-if="flexibleFixed" type="warning" show-icon :closable="false"
                        title="时间灵活时一人可以签好几轮到，不能按时段总长固定计；保存时改为按签到签退计" />
            </el-form-item>
            <el-form-item label="备注" class="fi-note"><el-input v-model="groupForm.note" /></el-form-item>
          </div>
        </template>
        <!-- v-show 不 v-if：新建时来回切类型，已填的岗位字段和攒下的学习材料不丢 -->
        <div v-if="!(isAssign && positionDlg.editing)" v-show="!isAssign">
        <!-- maxlength 跟着库里这几列的长度：不在这儿拦，超长要到保存那一下
             才被后端打回来 -->
        <el-form-item label="岗位名称" required><el-input v-model="stationForm.name"
                    maxlength="128" placeholder="如：东门引导" /></el-form-item>
        <el-form-item v-if="isPost" label="服务时段" required>
          <PeriodEditor v-model="stationForm.periods" :tip="POST_PERIOD_TIP" />
        </el-form-item>
        <el-form-item label="服务地点"><el-input v-model="stationForm.location"
                    maxlength="128"
                    placeholder="如：世纪馆北门（留空则用活动地点）" /></el-form-item>
        <el-form-item label="名额" required>
          <el-input-number v-model="stationForm.quota" :min="1" :disabled="finishedEdit" />
        </el-form-item>
        <el-form-item label="候补名额">
          <el-input-number v-model="stationForm.waitlist_quota" :min="0" :disabled="finishedEdit" />
          <span class="dim" style="margin-left:12px">满员后可排队的人数，0 = 不设候补</span>
        </el-form-item>
        <el-form-item label="组长">
          <el-checkbox v-model="stationForm.needs_leader" :disabled="finishedEdit">本组需要</el-checkbox>
          <el-input-number v-model="stationForm.leader_count" :min="1" :max="20"
                           :disabled="!stationForm.needs_leader || finishedEdit"
                           style="width:100px;margin:0 8px" />
          <span>位组长</span>
          <div class="dim" style="width:100%">在「志愿者管理」页面指定，报名时志愿者可表态供您参考。</div>
          <template v-if="stationForm.needs_leader">
            <el-checkbox v-model="stationForm.leader_auto" :disabled="finishedEdit">根据报名意愿自动设置组长</el-checkbox>
            <div class="dim" style="width:100%">
              按报名先后，报名时愿意担任组长的志愿者自动成为组长，直到满 {{ stationForm.leader_count }} 位；组长退出或调走后，由下一位愿意的志愿者顶上。管理者手动取消的组长不会被自动设回。
            </div>
          </template>
        </el-form-item>
        <el-form-item v-if="stationForm.needs_leader" label="组长任务" required>
          <el-input v-model="stationForm.leader_task" maxlength="256" show-word-limit
                    placeholder="组长要带队做什么：如 带队进场、清点人数、结束后对账" />
          <div v-if="stationForm.group_name?.trim()" class="dim">
            一个岗位组共用组长人数和自动设置组长，也共用这一份任务：保存时会同步到本活动里同组的其他岗位。
          </div>
        </el-form-item>
        <el-form-item v-if="showGroupField" label="岗位组">
          <el-input v-model="stationForm.group_name" style="width:220px" :disabled="finishedEdit"
                    maxlength="64" placeholder="如：东门片区（选填）" />
          <div class="dim">组名相同的岗位是一个组，共用一名组长（如有）；留空则本岗位自成一组</div>
        </el-form-item>
        <el-form-item label="志愿服装">
          <el-radio-group v-model="stationForm.attire">
            <el-radio value="none">无要求</el-radio>
            <el-radio value="issued">统一发放</el-radio>
            <el-radio value="own">志愿者自备</el-radio>
          </el-radio-group>
          <div class="dim">统一发放可在「志愿服装」页下载领取/归还码，支持志愿者扫码登记或管理者手动登记</div>
        </el-form-item>
        <!-- 三处备注出现即必填：左侧红星，saveStation 与后端各拦一道 -->
        <el-form-item v-if="stationForm.attire !== 'none'" label="服装备注" required>
          <el-input v-model="stationForm.attire_note" maxlength="256" show-word-limit
                    :placeholder="stationForm.attire === 'issued'
                      ? '领取/归还方式：如 活动前一天 8:00 在 学活124 领取'
                      : '样式要求：如 白色上衣、深色长裤、运动鞋'" />
        </el-form-item>
        <el-form-item label="条件要求">
          <div class="two-col">
            <el-select v-model="stationForm.campusReq" multiple clearable collapse-tags
                       :disabled="finishedEdit" placeholder="校区（不限）">
              <el-option v-for="c in campuses" :key="c" :value="c" :label="c" />
            </el-select>
            <el-select v-model="stationForm.stageReq" multiple clearable collapse-tags
                       :disabled="finishedEdit" placeholder="学段（不限）">
              <el-option v-for="s in stages" :key="s" :value="s" :label="s" />
            </el-select>
          </div>
          <div class="two-col" style="margin-top:8px">
            <el-select v-model="stationForm.genderReq" clearable :disabled="finishedEdit"
                       placeholder="性别（不限）">
              <el-option value="女" label="限女生" /><el-option value="男" label="限男生" />
            </el-select>
            <el-select v-model="stationForm.collegeReq" multiple clearable collapse-tags
                       filterable :disabled="finishedEdit" placeholder="学院（不限）">
              <el-option v-for="c in colleges" :key="c" :value="c" :label="c" />
            </el-select>
          </div>
        </el-form-item>
        <el-form-item label="服务任务" required><el-input v-model="stationForm.service_task"
                    type="textarea" :rows="2"
                    placeholder="这个岗位做什么，如：在北门引导来访家长，协助检录。" /></el-form-item>
        <!-- 岗位要求是给人看的文字，与上面「条件要求」那种系统拿去拦人的硬条件不同 -->
        <el-form-item label="岗位要求"><el-input v-model="stationForm.position_requirement"
                    type="textarea" :rows="2"
                    placeholder="选填。对志愿者的要求，如：需参与培训等" /></el-form-item>
        <div class="more-head" data-test="more-head" role="button" tabindex="0"
             @click="moreOpen = !moreOpen" @keydown.enter.prevent="moreOpen = !moreOpen">
          <span class="more-title">{{ moreTitle }}</span>
          <span class="more-toggle">{{ moreOpen ? '收起' : '展开' }}</span>
        </div>
        <!-- v-show 不 v-if：收起时学习材料里攒下的待传文件不能丢 -->
        <div v-show="moreOpen">
        <template v-if="isPost">
          <el-form-item label="确认名单" class="fi-lock">
            <span class="dim" style="margin-right:8px">开场前</span>
            <el-input-number v-model="stationForm.lock_hours" :min="0" :max="rules.lock_hours_max"
                             :disabled="finishedEdit" />
            <span class="dim" style="margin-left:8px">小时自动确认名单</span>
            <div class="dim" style="margin-top:4px">
              确认名单后仍接受报名，候补照常自动转正；此后退出岗位的志愿者会被记录一次。
              上限 {{ rules.lock_hours_max }} 小时，0 = 不自动确认，可随时在岗位设置里手动确认或取消确认。
            </div>
          </el-form-item>
          <el-form-item label="时间灵活">
            <el-checkbox v-model="stationForm.flexible_time" :disabled="finishedEdit">
              时间灵活 / 待定（可多次签到）
            </el-checkbox>
            <div class="dim">
              适用于长期招募、具体服务时间报名后协商的岗位：每开一张新签到码，志愿者可以再签到、签退一次，
              时长按每次签到签退累加；某次没签退的，按那张码的截止时间记并待核。
            </div>
          </el-form-item>
          <el-form-item label="时长认定">
            <el-radio-group v-model="stationForm.hours_mode">
              <el-radio value="checkin">扫码计时</el-radio>
              <el-radio value="fixed" :disabled="stationForm.flexible_time">固定计时</el-radio>
              <el-radio value="none">不计时长</el-radio>
            </el-radio-group>
            <div class="dim" style="width:100%">{{ HOURS_HINT[stationForm.hours_mode] }}</div>
            <el-alert v-if="postFlexibleFixed" type="warning" show-icon :closable="false"
                      title="时间灵活的岗位一人可以签好几轮到，不能按时段总长固定计；保存时改为按签到签退计" />
          </el-form-item>
        </template>
        <!-- 岗位群码单独保存（PUT /positions/{id}/group-qr），见 saveGroupQr -->
        <el-form-item v-if="!finishedEdit" label="岗位群二维码" class="fi-group-qr">
          <div v-file-drop="{ disabled: groupQrUploading }" class="contacts-box">
            <el-upload :show-file-list="false" :http-request="uploadGroupQr"
                       :disabled="groupQrUploading"
                       accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp">
              <UploadBox what="二维码图片" tip="png/jpg/webp，不超过 2MB"
                         :loading="groupQrUploading" />
            </el-upload>
            <div class="dim">选填。设置后，该岗位的志愿者除了活动联络群，还会看到岗位群二维码。</div>
            <div v-if="stationForm.group_qr" class="qr-preview">
              <img v-if="groupQrSrc" :src="groupQrSrc" alt="岗位群二维码" />
              <el-button link type="danger" size="small"
                         @click="stationForm.group_qr = ''">移除图片</el-button>
            </div>
          </div>
        </el-form-item>
        <!-- 可选劳务只在活动按岗位分别选择报酬方式时生效，别的方式下不显示 -->
        <el-form-item v-if="payByPosition" label="报酬方式">
          <el-checkbox v-model="stationForm.pay_optional">本岗位可选劳务</el-checkbox>
          <div class="dim">按需勾选。若勾选，志愿者确认时长时选择报酬方式，劳务与志愿时长二选一</div>
        </el-form-item>
        <el-form-item v-if="payByPosition && stationForm.pay_optional" label="劳务备注" required
                      class="fi-pay-note">
          <el-input v-model="stationForm.pay_note" maxlength="256" show-word-limit
                    placeholder="标准与发放方式：如 60元/小时，活动后一周内发放" />
        </el-form-item>
        <el-form-item label="培训内容" class="fi-training"><el-input v-model="stationForm.training_note"
                    type="textarea" :rows="2"
                    placeholder="选填，可后续添加" /></el-form-item>
        <el-form-item v-if="isPost" label="备注" class="fi-note">
          <el-input v-model="stationForm.note" maxlength="512"
                    placeholder="选填，志愿者在活动页看得到：如 雨天顺延" />
        </el-form-item>
        <el-form-item label="学习材料">
          <!-- 学习材料在「活动资料」里管：这里只显示份数，点了跳过去并按这个岗位筛好 -->
          <div v-if="positionDlg.editing" class="material-jump">
            <span v-if="positionDlg.editing.attachments?.length" class="muted">
              {{ positionDlg.editing.attachments.length }} 份
            </span>
            <el-button v-if="isPublic" @click="openLibraryFor(positionDlg.editing.id)">在「活动资料」中管理</el-button>
          </div>
          <span v-else class="muted">保存岗位后，可在「活动资料」中为它添加学习材料</span>
        </el-form-item>
        </div>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="positionDlg.visible = false">取消</el-button>
        <el-button v-if="isAssign" type="primary" :loading="savingGroup"
                   @click="saveShift">保存</el-button>
        <el-button v-else type="primary" :loading="savingStation" @click="saveStation">保存</el-button>
      </template>
    </el-dialog>

    <!-- 复制岗位：同一份安排换个时间、换一批人 -->
    <el-dialog v-model="copyDlg.visible"
               :title="`复制岗位「${copyDlg.source?.name || ''}」`" width="620"
               :before-close="guardCopy" @opened="guardCopy.snap">
      <p class="dim">
        复制出一条新岗位：名额、条件、组长、服装、劳务与学习材料都带过来，报名与签到不带；
        原岗位的培训/彩排也沿用该名称。调整时段后，该时间可换为另一批人员。
      </p>
      <el-form label-width="100px">
        <el-form-item label="岗位名称" required>
          <el-input v-model="copyDlg.name" maxlength="128" />
        </el-form-item>
        <el-form-item label="服务时段" required>
          <PeriodEditor v-model="copyDlg.periods" :tip="POST_PERIOD_TIP" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="copyDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="copyDlg.busy" @click="saveCopyPost">复制</el-button>
      </template>
    </el-dialog>

    <!-- 详情（点击名称）：一批统一分配，或一条岗位 -->
    <el-dialog v-model="gdVisible" :title="(gdData?.name || '') + ' · 报名后统一分配详情'" width="460">
      <el-descriptions v-if="gdData" :column="1" border>
        <el-descriptions-item label="服务时段">{{ gdData.time_text }}</el-descriptions-item>
        <el-descriptions-item label="人数">已报名 {{ gdData.enrolled }} / {{ gdData.capacity }}
          <span class="dim">（候补 {{ gdData.waitlist_count }} 人）</span></el-descriptions-item>
        <el-descriptions-item label="说明">{{ gdData.note || '—' }}</el-descriptions-item>
        <el-descriptions-item v-if="gdData.conflicts_with?.length" label="不能同时报名">
          {{ conflictNames(gdData) }}
        </el-descriptions-item>
      </el-descriptions>
    </el-dialog>
    <el-dialog v-model="sdVisible" :title="(sdData?.name || '') + ' · 岗位详情'" width="460">
      <el-descriptions v-if="sdData" :column="1" border>
        <el-descriptions-item v-if="sdWhere" label="所属报名后统一分配">{{ sdWhere }}</el-descriptions-item>
        <el-descriptions-item label="服务时段">{{ sdData.shift.time_text }}</el-descriptions-item>
        <el-descriptions-item v-if="sdConflicts" label="不能同时报名">{{ sdConflicts }}</el-descriptions-item>
        <el-descriptions-item label="时长认定">{{ HOURS_LABEL[sdData.shift.hours_mode] }}</el-descriptions-item>
        <el-descriptions-item label="服务地点">{{ sdData.location || act.location || '待定' }}</el-descriptions-item>
        <el-descriptions-item label="名额">{{ sdData.enrolled }}/{{ sdData.quota }}</el-descriptions-item>
        <el-descriptions-item label="条件要求">{{ sdData.requirement_desc }}</el-descriptions-item>
        <el-descriptions-item label="服务任务"><span class="pre">{{ sdData.service_task || '—' }}</span></el-descriptions-item>
        <el-descriptions-item label="岗位要求"><span class="pre">{{ sdData.position_requirement || '—' }}</span></el-descriptions-item>
        <el-descriptions-item label="志愿服装">{{ sdData.attire_text || '无要求' }}</el-descriptions-item>
        <el-descriptions-item label="报酬方式">{{ sdData.pay_text || '志愿时长' }}</el-descriptions-item>
        <el-descriptions-item label="培训内容"><span class="pre">{{ sdData.training_note || '—' }}</span></el-descriptions-item>
      </el-descriptions>
    </el-dialog>

    <!-- 岗位冲突：一行一对「A ⇄ B」。时段重叠的那几对本来就不能同时报，灰着列出来 -->
    <el-dialog v-model="conflictDlg.visible" title="岗位冲突" width="560">
      <div v-loading="conflictDlg.loading">
        <p class="dim conflict-note">
          设为冲突的两个岗位，志愿者只能报其中一个；管理者补招、录取、调岗时只提示。已经同时报了两个的人不受影响。
        </p>
        <el-alert v-if="structureLocked" type="info" :closable="false" show-icon
                  title="当前只读：改岗位冲突要先进入调整状态" />
        <div v-else-if="!isOver" class="conflict-add">
          <el-select v-model="conflictDlg.a" placeholder="选择岗位" filterable
                     data-test="conflict-a" class="conflict-pick">
            <el-option v-for="o in conflictDlg.options" :key="o.shift_id"
                       :value="o.shift_id" :label="o.label" />
          </el-select>
          <span>⇄</span>
          <el-select v-model="conflictDlg.b" placeholder="选择岗位" filterable
                     data-test="conflict-b" class="conflict-pick">
            <el-option v-for="o in conflictDlg.options" :key="o.shift_id"
                       :value="o.shift_id" :label="o.label"
                       :disabled="o.shift_id === conflictDlg.a" />
          </el-select>
          <el-button type="primary" plain data-test="conflict-add" @click="addConflict">添加</el-button>
        </div>
        <div v-for="r in conflictDlg.pairs" :key="r.a + r.b" class="conflict-row">
          <span class="conflict-names">{{ conflictLabel(r.a) }} ⇄ {{ conflictLabel(r.b) }}</span>
          <el-text v-if="r.both_count" type="warning" size="small">
            已有 {{ r.both_count }} 人同时报了这两个岗位
          </el-text>
          <el-button v-if="!addLocked" size="small" link type="danger"
                     @click="removeConflict(r)">删除</el-button>
        </div>
        <div v-for="r in conflictDlg.auto" :key="'auto' + r.a + r.b" class="conflict-row dim">
          <span class="conflict-names">{{ conflictLabel(r.a) }} ⇄ {{ conflictLabel(r.b) }}</span>
          <el-tag size="small" type="info">时段重叠，自动</el-tag>
        </div>
        <el-empty v-if="!conflictDlg.loading && !conflictDlg.pairs.length && !conflictDlg.auto.length"
                  :image-size="60" description="还没有设置岗位冲突" />
      </div>
      <template #footer>
        <el-button @click="conflictDlg.visible = false">{{ addLocked ? '关闭' : '取消' }}</el-button>
        <el-button v-if="!addLocked" type="primary" :loading="conflictDlg.saving"
                   data-test="conflict-save" @click="saveConflicts">保存</el-button>
      </template>
    </el-dialog>

    <!-- 调岗：把一个人换到另一个岗位，可以跨场次（普通岗位一岗一场） -->
    <el-dialog v-model="moveDlg.visible" title="调岗" width="460"
               :before-close="guardMove" @opened="guardMove.snap">
      <el-form label-width="90px">
        <el-form-item label="志愿者">
          <span>{{ moveDlg.row?.user.name }}</span>
          <span class="dim" style="margin-left:8px">
            现在在「{{ moveDlg.row?.position_name || '待分配' }}」·
            {{ moveDlg.row?.time_text }}
          </span>
        </el-form-item>
        <el-form-item label="调至岗位" required>
          <el-select v-model="moveForm.position" style="width:100%" placeholder="选择岗位">
            <el-option-group v-for="grp in moveTargets" :key="grp.key" :label="grp.label">
              <el-option v-for="p in grp.items" :key="p.id" :value="p.id" :label="p.label" />
            </el-option-group>
          </el-select>
          <div class="dim">
            换到别的岗位就是换时段：新岗位的时间地点会通知本人，原岗位空出的位子
            按候补顺序递补，组长身份一并卸任。
          </div>
        </el-form-item>
        <el-form-item v-if="moveDlg.row && !moveDlg.row.allow_reassign" label="">
          <el-alert type="warning" :closable="false" show-icon
                    title="本人报名时选了不接受调剂，调整会计入留痕" />
        </el-form-item>
        <el-form-item label="">
          <el-checkbox v-model="moveForm.force">
            名额已满、条件不符时强制调岗，计入留痕
          </el-checkbox>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="moveDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="moveDlg.saving" @click="doMove">确认调岗</el-button>
      </template>
    </el-dialog>

    <!-- 补招：负责人直接把一批人加进某个岗位；先预览逐个能不能加，再确认 -->
    <el-dialog v-model="walkinDlg.visible" title="补招志愿者" width="560"
               :before-close="guardWalkin" @opened="guardWalkin.snap">
      <el-form v-show="walkinDlg.step === 'form'" label-width="90px">
        <el-form-item label="学号" required>
          <el-input v-model="walkinForm.sid" type="textarea" :rows="4"
                    placeholder="一行一个学号，也可用逗号、空格、顿号隔开；可从表格里复制一列粘贴" />
          <div class="dim">以下设置对这批人统一生效，党校与非党校同学，可分两次添加</div>
        </el-form-item>
        <el-form-item label="岗位" required>
          <el-select v-model="walkinForm.position" style="width:100%" placeholder="选择岗位">
            <el-option-group v-for="grp in positionGroups" :key="grp.key" :label="grp.label">
              <el-option v-for="p in grp.items" :key="p.id" :value="p.id" :label="p.label" />
            </el-option-group>
          </el-select>
          <div class="dim">报名后统一分配的那几批可选择「待分配」，排班时再确定岗位</div>
        </el-form-item>
        <el-form-item label="调剂意愿">
          <el-checkbox v-model="walkinForm.allowReassign">本人接受岗位调剂</el-checkbox>
        </el-form-item>
        <!-- 补招不自动连带培训/彩排：赶不赶得上、要不要去，由负责人勾 -->
        <el-form-item v-if="walkinAttached.length" label="培训/彩排">
          <el-checkbox-group v-model="walkinForm.attached">
            <el-checkbox v-for="a in walkinAttached" :key="a.id" :value="a.id"
                         style="display:block">
              {{ a.kind_label }}「{{ a.name }}」<span class="dim">{{ a.time_text }}</span>
            </el-checkbox>
          </el-checkbox-group>
          <div class="dim">默认不报；勾上的一并报上</div>
        </el-form-item>
        <!-- 党校同学只能从这里加进来 -->
        <el-form-item label="党校同学">
          <el-checkbox v-model="walkinForm.party">是党校同学</el-checkbox>
          <div class="dim">时长带「党校」标签，不进时长导出表，也不计入本人的累计时长</div>
        </el-form-item>
        <el-form-item label="">
          <el-checkbox v-model="walkinForm.force">
            名额已满时强制加入，计入留痕
          </el-checkbox>
        </el-form-item>
      </el-form>
      <div v-if="walkinDlg.step !== 'form'">
        <p class="walkin-sum">{{ walkinSummary }}</p>
        <el-table :data="walkinDlg.items" size="small" max-height="320">
          <el-table-column prop="student_id" label="学号" width="110" />
          <el-table-column prop="name" label="姓名" width="90" />
          <el-table-column label="结果" min-width="200">
            <template #default="{ row }">
              <el-tag :type="WALKIN_STATUS[row.status].type" size="small">
                {{ walkinDlg.step === 'done' && row.status === 'added'
                  ? '已加入' : WALKIN_STATUS[row.status].label }}
              </el-tag>
              <div v-if="row.message" class="dim">{{ row.message }}</div>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="walkinDlg.step === 'preview'" class="walkin-opts">
          <el-checkbox v-if="walkinDlg.counts.clash || walkinForm.confirm"
                       v-model="walkinForm.confirm" @change="previewWalkin">
            时段冲突的也加入
          </el-checkbox>
          <el-checkbox v-if="walkinDlg.counts.full || walkinForm.force"
                       v-model="walkinForm.force" @change="previewWalkin">
            名额已满的强制加入，计入留痕
          </el-checkbox>
        </div>
      </div>
      <template #footer>
        <template v-if="walkinDlg.step === 'form'">
          <el-button @click="walkinDlg.visible = false">取消</el-button>
          <el-button type="primary" :loading="walkinDlg.saving" @click="previewWalkin">
            下一步
          </el-button>
        </template>
        <template v-else-if="walkinDlg.step === 'preview'">
          <el-button @click="walkinDlg.step = 'form'">返回修改</el-button>
          <el-button type="primary" :loading="walkinDlg.saving"
                     :disabled="!walkinDlg.counts.added" @click="addWalkin">
            确认加入 {{ walkinDlg.counts.added }} 人
          </el-button>
        </template>
        <el-button v-else type="primary" @click="walkinDlg.visible = false">完成</el-button>
      </template>
    </el-dialog>

    <!-- 发送通知 -->
    <el-dialog v-model="notifyDlg.visible" title="发送通知" width="540"
               :before-close="guardNotify" @opened="guardNotify.snap">
      <!-- 文件拖进弹窗、或截图粘进标题/内容框，都当附件；附件满了就不接 -->
      <el-form v-file-drop="{ disabled: notifyDlg.uploading }" label-width="90px">
        <el-form-item label="发送范围" required>
          <el-radio-group v-model="notifyForm.scope">
            <el-radio-button value="all">全部志愿者</el-radio-button>
            <el-radio-button value="positions">指定岗位</el-radio-button>
            <el-radio-button value="not_checked_in">指定岗位未到岗</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="notifyForm.scope !== 'all'" label="选择岗位" required>
          <el-select v-model="notifyForm.position_ids" multiple clearable collapse-tags
                     collapse-tags-tooltip style="width:100%" placeholder="可多选">
            <el-option-group v-for="grp in positionGroups" :key="grp.key" :label="grp.label">
              <el-option v-for="p in grp.items" :key="p.id" :value="p.id" :label="p.label" />
            </el-option-group>
          </el-select>
        </el-form-item>
        <el-form-item label="通知标题" required>
          <el-input v-model="notifyForm.title" maxlength="128" show-word-limit
                    placeholder="如：明日签到时间提醒" />
        </el-form-item>
        <el-form-item label="通知内容" required>
          <el-input v-model="notifyForm.content" type="textarea" :rows="4"
                    placeholder="请输入通知正文" />
        </el-form-item>
        <el-form-item label="链接">
          <div style="width:100%">
            <template v-for="(l, i) in notifyForm.links" :key="i">
              <div class="notify-link">
                <el-input v-model="l.name" maxlength="20" placeholder="名称（选填）" class="nl-name" />
                <el-input v-model="l.url" placeholder="https://..." class="nl-url"
                          :class="{ 'is-bad': badNotifyUrl(l.url) }" />
                <el-button link type="danger" size="small"
                           @click="notifyForm.links.splice(i, 1)">移除</el-button>
              </div>
              <div v-if="badNotifyUrl(l.url)" class="notify-link-err">
                第 {{ i + 1 }} 个链接的网址需以 http:// 或 https:// 开头
              </div>
            </template>
            <el-button v-if="notifyForm.links.length < NOTIFY_LINK_LIMIT" size="small"
                       @click="notifyForm.links.push({ name: '', url: '' })">＋ 添加链接</el-button>
            <div class="dim">最多 {{ NOTIFY_LINK_LIMIT }} 个，志愿者在平台「消息通知」里点开</div>
          </div>
        </el-form-item>
        <el-form-item label="附件">
          <div style="width:100%">
            <div v-for="(f, i) in notifyForm.files" :key="f.id" class="notify-file">
              <span>{{ f.title }}</span>
              <el-button link type="danger" size="small"
                         @click="notifyForm.files.splice(i, 1)">移除</el-button>
            </div>
            <el-upload v-if="notifyForm.files.length < NOTIFY_FILE_LIMIT" :show-file-list="false"
                       :http-request="uploadNotifyFile" :disabled="notifyDlg.uploading">
              <UploadBox small what="附件" :loading="notifyDlg.uploading"
                         :tip="`最多 ${NOTIFY_FILE_LIMIT} 个，志愿者在平台「消息通知」里下载`" />
            </el-upload>
          </div>
        </el-form-item>
        <el-form-item label="">
          <el-checkbox v-model="notifyForm.need_ack">要求志愿者签收</el-checkbox>
          <div class="dim">
            勾选后，志愿者的通知会显红并附「我已知悉」按钮，可在「签收情况」查看并一键提醒。
            仅重要通知勾选。
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="notifyDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="notifyDlg.saving" @click="sendNotify">发送</el-button>
      </template>
    </el-dialog>

    <!-- 问卷结果：按岗位挑人导出，附件按「场次/岗位」分文件夹 -->
    <el-dialog v-model="answersDlg.visible" title="导出问卷结果" width="480">
      <el-form label-width="56px">
        <el-form-item label="岗位">
          <el-select v-model="answersDlg.positions" multiple clearable collapse-tags
                     collapse-tags-tooltip placeholder="全部岗位" style="width:100%">
            <el-option-group v-for="grp in positionGroups" :key="grp.key" :label="grp.label">
              <el-option v-for="p in grp.items" :key="p.id" :value="p.id" :label="p.label" />
            </el-option-group>
          </el-select>
        </el-form-item>
      </el-form>
      <div class="dim">
        导出名单包含已录取人员，每人每个岗位一行；不选择即导出全部。选择岗位时，尚未分配岗位的人员不在其中。
        问卷中包含上传文件时，将询问是否打包下载，附件按「岗位」分文件夹。
      </div>
      <template #footer>
        <el-button @click="answersDlg.visible = false">取消</el-button>
        <el-button type="primary" @click="doAnswersExport">导出</el-button>
      </template>
    </el-dialog>

    <!-- 智能起草岗位（新建 → 智能起草）与让 AI 改岗位（悬浮按钮）：只在「岗位设置」页签、
         能改结构的时候出现（草稿或调整中） -->
    <template v-if="tab === 'tree' && !isRecord && !isOver && !structureLocked">
      <AiStructureAssist ref="aiDraft" :activity-id="activityId" @created="loadAll" />
      <AiPostsRevise ref="aiRevise" :activity-id="activityId" :rows="editRows"
                     :total="postRows.filter(editable).length" @saved="afterBatch" />
    </template>

    <!-- 基本信息编辑 -->
    <!-- 「时长管理」页上改报酬方式：和基本信息里那一项是同一份 -->
    <el-dialog v-model="payDlg.visible" title="报酬方式" width="560"
               :before-close="guardPay" @opened="guardPay.snap">
      <el-form label-width="88px">
        <PayModeFields :model-value="payDlg.form" :record="isRecord" />
      </el-form>
      <div v-if="hours.length" class="dim">修改报酬方式将撤销时长核准，并清除志愿者已选的报酬方式和确认。</div>
      <template #footer>
        <el-button @click="payDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="payDlg.busy" @click="savePayMode">保存</el-button>
      </template>
    </el-dialog>

    <!-- 指定一段手动加扣或调整计入哪个岗位（按岗位分别选择时） -->
    <el-dialog v-model="anchorDlg.visible" title="指定计入" width="480">
      <p class="dim">{{ anchorDlg.name }} · {{ anchorDlg.part?.label }} {{ anchorDlg.part?.hours }} 小时</p>
      <el-form label-width="88px">
        <el-form-item label="计入岗位">
          <el-select v-model="anchorDlg.unit" style="width:100%">
            <el-option v-if="anchorDlg.part?.hours > 0" value="" label="不计入具体岗位" />
            <el-option v-for="u in anchorDlg.units" :key="u.key" :value="u.key" :label="u.label" />
          </el-select>
        </el-form-item>
        <template v-if="!anchorDlg.unit">
          <el-form-item label="报酬方式">
            <el-checkbox v-model="anchorDlg.pay_optional">可选劳务</el-checkbox>
          </el-form-item>
          <el-form-item v-if="anchorDlg.pay_optional" label="劳务备注" required>
            <el-input v-model="anchorDlg.pay_note" maxlength="256"
                      placeholder="标准与发放方式：如 80 元/次" />
          </el-form-item>
        </template>
      </el-form>
      <div class="dim">计入某个岗位后，本段时长按该志愿者在该岗位所选的报酬方式确定；修改后将撤销核准，并清除该志愿者的确认。</div>
      <template #footer>
        <el-button @click="anchorDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="anchorDlg.busy" @click="saveAnchor">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="editBase" title="编辑活动基本信息" width="620"
               :before-close="guardBase" @opened="guardBase.snap">
      <el-alert v-if="isOver" type="info" :closable="false" show-icon
                title="活动已结束。提交时长审核前，仍可修改活动信息，保存后不通知志愿者；活动类型、招募范围和报名时间不得修改。" />
      <ActivityForm v-model="baseForm" v-model:range="baseRange" :modes="modes"
                    :status="act.status" :finished="isOver" />
      <template #footer>
        <el-button @click="editBase = false">取消</el-button>
        <el-button type="primary" :loading="savingBase" @click="saveBase()">
          {{ isPublic && !act.editing && !isOver ? '保存并通知变更' : '保存' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, h, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, ElTag } from 'element-plus'
import { api, download as dl, downloadExport, fmtDT, fmtShortDT, pageUrl, qrBase,
         uploadFile, withConflictConfirm } from '../api'
import AiStructureAssist from '../components/AiStructureAssist.vue'
import AiPostsRevise from '../components/AiPostsRevise.vue'
import PostBatchDialog from '../components/PostBatchDialog.vue'
import { loadRules, rules } from '../composables/platformRules'
import AssignPanel from '../components/AssignPanel.vue'
import UploadBox from '../components/UploadBox.vue'
import CheckinPanel from '../components/CheckinPanel.vue'
import RefreshBar from '../components/RefreshBar.vue'
import AttirePanel from '../components/AttirePanel.vue'
import ActivityLibrary from '../components/ActivityLibrary.vue'
import AuditChanges from '../components/AuditChanges.vue'
import DataCards from '../components/DataCards.vue'
import FoldTitle from '../components/FoldTitle.vue'
import ActivityForm from '../components/ActivityForm.vue'
import PayModeFields from '../components/PayModeFields.vue'
import { PAY_MODES } from '../composables/activityForm'
import ArchiveDrawer from '../components/ArchiveDrawer.vue'
import DateTimeField from '../components/DateTimeField.vue'
import ScoreAlert from '../components/ScoreAlert.vue'
import ViolationDialog from '../components/ViolationDialog.vue'
import FormBuilder from '../components/FormBuilder.vue'
import AnswerList from '../components/AnswerList.vue'
import HoursParts from '../components/HoursParts.vue'
import ApplicationList from '../components/ApplicationList.vue'
import ReviewPanel from '../components/ReviewPanel.vue'
import RecordRosterPanel from '../components/RecordRosterPanel.vue'
import ActivityOverviewCard from '../components/ActivityOverviewCard.vue'
import VbNamesInput from '../components/VbNamesInput.vue'
import ProjectFileSlot from '../components/ProjectFileSlot.vue'
import PeriodEditor from '../components/PeriodEditor.vue'
import { activityBody, activityToForm, validateActivity } from '../composables/activityForm'
import { useQrImage } from '../composables/authedImage'
import { uploadImage } from '../composables/uploadImage'
import { useNarrow } from '../composables/useNarrow'
import { useCloseGuard } from '../composables/closeGuard'
import { DAY_END, DAY_START, auth, canSee } from '../store'
import { parseTime, serverNow } from '../composables/signNow'

const route = useRoute()
const act = ref(null)
const narrow = useNarrow()
// 支持 ?tab=roster 直达页签；没带时等活动加载完再定（见 loadAll）
const tab = ref(String(route.query.tab || ''))
// 未发布（草稿/待审批/待发布）只留 岗位设置 / 管理者 / 变更记录：那时一个报名的人
// 都没有，名单、签到、服装、导出、签收全是空页
// 页头状态与活动列表同一口径（后端 admin_status_of）：还没公开的三态和等外联
// 确认的两态照 status 显示，发布之后按时间算，不然报名还没开始也写「报名中」
const ADMIN_STATUSES = ['draft', 'pending', 'approved', 'vb_pending', 'completed']
const STATUS_TYPES = {
  draft: 'info', pending: 'warning', approved: 'primary', upcoming: 'warning',
  published: 'success', ongoing: 'success', closed: 'info', finished: 'info',
  vb_pending: 'warning', completed: 'success',
}
const headStatus = computed(() => {
  const a = act.value
  const own = ADMIN_STATUSES.includes(a.status) || !a.display_status
  const code = own ? a.status : a.display_status
  return { type: STATUS_TYPES[code], label: own ? a.status_label : a.display_label }
})
const isPublic = computed(() =>
  ['published', 'closed', 'finished', 'vb_pending', 'completed'].includes(act.value?.status))
// 时长补录（或自行管理）：没有场次、报名、签到，只有名单导入与时长结账
const isRecord = computed(() => act.value?.recruit_mode === 'record')
const formDlg = ref(false)
const formBuilder = ref(null)
/** 关报名问卷弹窗：题目有改动没保存就先问，保存 / 不保存（丢掉改动）/ 继续编辑 */
async function closeFormDlg(done) {
  const fb = formBuilder.value
  if (!fb?.dirty()) return done()
  try {
    await ElMessageBox.confirm('报名问卷有改动尚未保存，是否保存？', '尚未保存', {
      type: 'warning', distinguishCancelAndClose: true,
      confirmButtonText: '保存', cancelButtonText: '不保存',
    })
    if (await fb.save()) done()
  } catch (action) {
    if (action === 'cancel') { fb.reload(); done() }   // 关掉提示框 = 继续编辑
  }
}
const formCount = ref(0)
// 问卷和岗位同一个时刻锁：没发布的，或者报名开始前直接改的那一段（见 preregOpen）
const formLocked = computed(() => isPublic.value && !preregOpen.value)
const formLabel = computed(() => (formLocked.value ? '查看报名问卷'
  : formCount.value ? `报名问卷（${formCount.value} 题）` : '设置报名问卷'))
const modes = ref({})
const colleges = ref([])
const campuses = ref([])
const stages = ref([])

/** {校区: [...], 学段: [...]}，空的那项不写进去——写了空数组等于「限定为空」。 */
function scopeTags(campusReq, stageReq) {
  const tags = {}
  if (campusReq?.length) tags['校区'] = campusReq
  if (stageReq?.length) tags['学段'] = stageReq
  return tags
}
const loading = ref(false)
const notFound = ref(false)
const loadError = ref('')
const savingGroup = ref(false)
const savingStation = ref(false)
const savingBase = ref(false)
const managers = ref([])
const newMgrSid = ref('')
const mgrQuery = ref('')
const mgrCandidates = ref([])
const mgrSearching = ref(false)

// —— 调岗 / 补招 ——
const moveDlg = ref({ visible: false, saving: false, row: null })
const moveForm = ref({ position: '', force: false })
const walkinDlg = ref({ visible: false, saving: false, step: 'form', items: [], counts: {} })
const walkinForm = ref({ sid: '', position: '', force: false, confirm: false,
                         allowReassign: true, attached: [], party: false })

// —— 发送通知 ——
const notifyDlg = ref({ visible: false, saving: false, uploading: false })
const notifyForm = ref({ scope: 'all', position_ids: [], title: '', content: '',
                         need_ack: false, files: [], links: [] })
const ackBatches = ref([])
// 各块数据上次拉成功的时刻，给刷新条显示（见 RefreshBar）
const ackAt = ref(0)
const rosterAt = ref(0)
const hoursAt = ref(0)

// —— 签收情况 ——
async function loadBatches() {
  ackBatches.value = await api.get(
    `/api/staff/activities/${activityId}/notify-batches`)
  ackAt.value = Date.now()
}

async function remindBatch(b) {
  const d = await api.post(`/api/staff/notify-batches/${b.batch_id}/remind`)
  ElMessage.success(`已催 ${d.count} 位未签收志愿者`)
  loadBatches()
}

// —— 岗位设置 ——
const groupForm = ref({})
// 岗位对话框一套三用：kind='post' 是普通岗位（自带时段，走 /posts），
// kind='assign' 是一批统一分配（走 /shifts，表单是 groupForm），
// kind='slot' 是统一分配下的分配岗位（时段是整批的，走 /positions）
const positionDlg = ref({ visible: false, editing: null, kind: 'post' })
const isPost = computed(() => positionDlg.value.kind === 'post')
const isAssign = computed(() => positionDlg.value.kind === 'assign')
const positionTitle = computed(() => {
  const ed = positionDlg.value.editing
  if (isPost.value) return ed ? '编辑岗位' : '新建岗位'
  if (isAssign.value) return ed ? '编辑报名后统一分配' : '新建岗位'
  return ed ? '编辑分配岗位' : '添加分配岗位'
})
const lockBusy = ref(false)
const lockHours = ref(2)

// —— 岗位弹窗的「其他选项」 ——
// 多数岗位用默认值就行的几项收在这里，默认收起。收起时标题上写出哪几项改过默认值，
// 不然改过的设置藏在里面，复制或修改时容易漏看
const moreOpen = ref(false)
const lockLabel = n => (n === 0 ? '不自动确认' : `确认名单（开场前 ${n} 小时）`)
/** 「其他选项」里和默认值不一样的那几项，按表单里的顺序。 */
const moreSummary = computed(() => {   // vuecheck: script-only
  const out = []
  // 清空了的数字框保存时按默认值存，这里也当默认
  const timing = f => {
    const n = f.lock_hours ?? rules.lock_hours_default
    if (n !== rules.lock_hours_default) out.push(lockLabel(n))
    if (f.flexible_time) out.push('时间灵活')
    if ((f.hours_mode || 'checkin') !== 'checkin') {
      out.push(`时长认定：${HOURS_LABEL[f.hours_mode]}`)
    }
  }
  if (isAssign.value) {
    const f = groupForm.value
    timing(f)
    if (f.note?.trim()) out.push('有备注')
    return out
  }
  const f = stationForm.value
  if (isPost.value) timing(f)
  if (f.group_qr) out.push('岗位群')
  if (payByPosition.value && f.pay_optional) out.push('可选劳务')
  if (f.training_note?.trim()) out.push('有培训内容')
  if (isPost.value && f.note?.trim()) out.push('有备注')
  const files = positionDlg.value.editing?.attachments?.length || 0
  if (files) out.push(`学习材料 ${files} 份`)
  return out
})
// 收起时的标题按表各写各的：统一分配批次和分配岗位里没有的项不写进去
const moreTitle = computed(() => {
  if (moreSummary.value.length) return `其他选项 · 已修改：${moreSummary.value.join('、')}`
  if (isAssign.value) return '其他选项（确认名单、时间灵活、时长认定、备注）'
  if (!isPost.value) return '其他选项（岗位群、报酬方式、培训内容、学习材料）'
  return '其他选项（确认名单、岗位群、报酬方式、培训内容等）'
})
// 岗位组跟着「需要组长」出现。同组别的岗位勾了需要组长时整组共用组长，这个岗位自己
// 没勾也已经在组里：打开时就填着组名的照样显示，不然组名被藏起来改不了
const showGroupField = computed(() => stationForm.value.needs_leader
  || positionDlg.value.hadGroup)
/** 弹窗表单填好之后调：编辑（含复制）时里面有项不是默认值就展开，新建收起。 */
function initPositionMore() {
  const d = positionDlg.value
  d.hadGroup = !!stationForm.value.group_name?.trim()
  moreOpen.value = !!(d.editing || d.copyFrom) && moreSummary.value.length > 0
}
// 校验没过的字段在「其他选项」里时，展开并滚到那一项，不然人看不到错在哪
const MORE_FIELDS = [
  [/劳务/, 'fi-pay-note'], [/确认名单/, 'fi-lock'], [/培训/, 'fi-training'],
  [/岗位群/, 'fi-group-qr'],
  [/(^|[^服装])备注/, 'fi-note'],
]
async function revealMore(cls) {
  moreOpen.value = true
  await nextTick()
  const el = [...document.querySelectorAll(`.el-dialog .${cls}`)]
    .find(x => x.offsetParent !== null)
  el?.scrollIntoView({ block: 'center' })
  el?.querySelector('input, textarea')?.focus()
}
/** 保存被后端打回时，报错说的是收起区里的字段就展开它。 */
function revealMoreFor(msg) {
  const hit = MORE_FIELDS.find(([re]) => re.test(String(msg || '')))
  if (hit) revealMore(hit[1])
}

// —— 编辑冻结 ——
async function startEditing() {
  const d = await api.post(`/api/staff/activities/${activityId}/edit-lock`)
  lockHours.value = d.auto_release_hours
  ElMessage.warning('已暂停报名，修改完成后请点击「保存并发布」')
  loadAll()
}

// 草稿 → 首次发布；编辑态 → 发布这批改动。对管理者都是「改完了，让学生看到」
// 草稿不能直接发布：要先过审批。approved 才轮到「保存并发布」
const canPublish = computed(() => !!act.value?.editing)

// 发布之后学生什么时候能报，由服务端按报名开始时间算好（act.publish_hint）；
// 页面不自己写死「即可报名」，报名还没开始的那些活动会被说成现在就能报
const publishConfirm = computed(() => act.value?.status === 'approved'
  ? `发布后学生即可看到活动，${act.value?.publish_hint}。确认发布？`
  : '恢复报名，并把改动通知志愿者？')

async function discardChanges() {
  try {
    await ElMessageBox.confirm(
      '这一轮调整过的岗位与活动信息都会还原成进入调整时的样子，'
      + '报名随即恢复。志愿者不会收到改动通知。',
      '放弃这次调整？',
      { type: 'warning', confirmButtonText: '放弃改动', cancelButtonText: '继续调整' })
  } catch { return }
  lockBusy.value = true
  try {
    const d = await api.post(`/api/staff/activities/${activityId}/discard-changes`)
    ElMessage.success(`已还原为进入调整时的安排（${d.restored} 处），报名已恢复`
      + (d.promoted ? `；已通知 ${d.promoted} 位候补确认转正` : ''))
    warnBusy(d.busy)
    await loadAll()
  } catch { /* 错误提示由 api 层统一弹出 */ } finally { lockBusy.value = false }
}

async function saveAndPublish() {
  lockBusy.value = true
  try {
    if (act.value.status === 'approved') {
      const d = await api.post(`/api/staff/activities/${activityId}/publish`)
      ElMessage.success(`已发布，学生即可看到活动，${d.hint}`)
    } else {
      const d = await api.post(`/api/staff/activities/${activityId}/publish-changes`)
      ElMessage.success((d.changes
        ? `已恢复报名，${d.changes} 项改动已通知志愿者`
        : '已恢复报名（本次没有实质改动）')
        + (d.promoted ? `；已通知 ${d.promoted} 位候补确认转正` : ''))
      warnBusy(d.busy)
    }
    // 等刷完再返回：离开本页的拦截里会先 await 它，编辑态还没刷掉的话，
    // 那一跳要是又走一遍拦截，人就被问第二遍
    await loadAll()
  } finally { lockBusy.value = false }
}

// 编辑态下离开本页：改动确实存下来了，但学生还在「报名暂停」里等着，
// 而这件事离开这一页就再也看不见——所以走之前必须拦一下。
onBeforeRouteLeave(async () => {
  if (!act.value?.editing) return true
  try {
    await ElMessageBox.confirm(
      `「${act.value.title}」还在调整状态，`
      + `报名暂停（${lockHours.value} 小时后系统才会自动恢复）。`,
      '改动还没发布',
      { type: 'warning', distinguishCancelAndClose: true,
        confirmButtonText: '保存并发布', cancelButtonText: '暂时离开' })
  } catch (e) {
    return e === 'cancel'      // 暂时离开=放行；点 X / Esc = 留在本页
  }
  await saveAndPublish()
  return true
})

// 复制岗位：原岗位的全部字段带过来，只改名字与时段
const copyDlg = ref({ visible: false, source: null, name: '', periods: [],
                      busy: false })
const stationForm = ref({})
const editBase = ref(false)
const baseForm = ref({})
const baseRange = ref([])
// 表单弹窗有改动没保存时，点叉或按 Esc 先问一句（见 composables/closeGuard.js）
const guardAttached = useCloseGuard(() => attForm.value)
// 新建时切过类型也算改动：两份表单连同类型一起比
const guardPosition = useCloseGuard(() => [positionDlg.value.kind, stationForm.value,
  groupForm.value, positionDlg.value.copyFrom])
const guardNotify = useCloseGuard(() => notifyForm.value)
const guardMove = useCloseGuard(() => moveForm.value)
const guardWalkin = useCloseGuard(() => walkinForm.value)
const guardBase = useCloseGuard(() => [baseForm.value, baseRange.value])
const guardApprove = useCloseGuard(() => approveDlg.value.deadline)
const guardDeadline = useCloseGuard(() => deadlineDlg.value.deadline)
const guardLock = useCloseGuard(() => [lockDlg.value.names, lockDlg.value.note])
const guardSubmit = useCloseGuard(() => [submitDlg.value.deptId, submitDlg.value.note,
                                          submitDlg.value.publishMode, submitDlg.value.publishAt])
const guardReopen = useCloseGuard(() => reopenDlg.value.regEnd)
const guardResolve = useCloseGuard(() => [resolveDlg.value.hours, resolveDlg.value.reply])
const guardCopy = useCloseGuard(() => [copyDlg.value.name, copyDlg.value.periods])
const gdVisible = ref(false)
const gdData = ref(null)
const sdVisible = ref(false)
const sdData = ref(null)
// 分配岗位是哪一批统一分配下的；普通岗位没有「所属」，这里是空串
const sdWhere = ref('')

function showGroupDetail(g) { gdData.value = g; gdVisible.value = true }
function showStationDetail(p, where = '') {
  sdData.value = p
  sdWhere.value = where
  sdVisible.value = true
}

// —— 名单/调配 ——
const roster = ref({ enrolled: [], waitlist: [], cancelled: [],
                     positions: [], shifts: [], roster_changes: [] })
// 名单的筛选条件：岗位（多选）、某一天、看哪一组人
const rosterPositions = ref([])
const rosterDay = ref('')
const rosterQuery = ref('')
// 手机上名单页几大块默认收起，点标题展开（见 FoldTitle）；电脑上始终展开
const rosterOpen = reactive({ enrolled: false, changes: false, waitlist: false,
                              excused: false, cancelled: false, manualHours: false })
const rosterShown = k => !narrow.value || rosterOpen[k]
const hours = ref([])
// 要人过目的排前面：待核（未签退/自动兜底且未确认）→ 未确认 → 已确认。
// 组内保持后端顺序，行对象引用不变，编辑框与勾选都不受影响。
const hoursRank = r => (r.pending || (r.auto_checkout && !r.confirmed) ? 0 : r.confirmed ? 2 : 1)
const hoursSorted = computed(
  () => [...hours.value].sort((a, b) => hoursRank(a) - hoursRank(b)))
const hoursLoading = ref(false)
const hoursSel = ref([])                       // 时长表勾选行
const hoursState = ref({})                     // 核准/锁定状态，这一页按它决定给哪些按钮
const approveDlg = ref({ visible: false, deadline: '', busy: false })
const deadlineDlg = ref({ visible: false, deadline: '', busy: false })
const remindBusy = ref(false)
const lockDlg = ref({ visible: false, early: false, names: [], note: '', busy: false })
// sign：add 加 / deduct 扣。扣减传负数（见后端 hours_manual），备注两边都必填。
// date：这段时长算哪一天的服务（不是今天录的日期），一次批量共用一个
const mh = ref({ userIds: [], sign: 'add', hours: 0.5, note: '', date: '',
                unit: '', pay_optional: false, pay_note: '' })

/** 这场活动服务的那一天，给手动时长当默认服务日期。
 *
 * 场次与补记录活动的开始时间都是本地裸时间串（2026-09-27T16:00），前 10 位就是
 * 本地日期；绕一遍 Date 再格式化，会随浏览器时区把日子串到前后一天去。
 */
function serviceDateOf(a) {
  const first = a?.shifts?.[0]
  const raw = first?.start_time || a?.held_periods?.[0]?.start_time || ''
  return String(raw).slice(0, 10)
}

// 默认服务日期是按活动填的：这场活动刷新多少次都不再动它（核准、确认报名都会
// 重新 loadAll，把管理者选过的日子刷回去等于白选），换活动才按新活动重填
let mhDateFor = ''

// 手动加时长的候选人 = 本活动全部场次的已报名志愿者（含未签到的）
// pick 模式却一个岗位都没有 = 学生根本报不了名
// 报名已经结束的活动，再说「暂停报名」只会让人困惑
const editLabel = computed(() =>
  act.value?.status === 'published' ? '调整岗位（暂停报名）' : '调整岗位')

// 已发布、还没到报名开始前那个锁定时刻、名单上也没人：同样直接改（后端给出
// prereg_lock_at）。到点重新拉一次活动，页面换成只读；没到点的长计时器分段续上
const preregOpen = ref(false)   // vuecheck: script-only
let preregTimer = null
function armPrereg() {
  clearTimeout(preregTimer)
  const at = act.value?.prereg_lock_at
  const ms = at ? new Date(at).getTime() - Date.now() : 0
  preregOpen.value = ms > 0
  if (ms > 0) {
    preregTimer = setTimeout(() => {
      if (new Date(at).getTime() <= Date.now()) loadAll()
      else armPrereg()
    }, Math.min(ms, 86400000))
  }
}
watch(() => act.value?.prereg_lock_at, armPrereg)
onUnmounted(() => clearTimeout(preregTimer))

// 已发布的活动，不进编辑态就不能动结构；没发布的（草稿、待审批、待发布）没人能报名，直接改。
// 结束后、提交时长审核前，已有岗位也能直接改（只放开时段、计时、劳务和文字，见 finishedEdit）
const structureLocked = computed(
  () => !!act.value && !['draft', 'pending', 'approved'].includes(act.value.status)
    && !act.value.editing && !preregOpen.value && !finishedEdit.value)
// 新建、复制、删除岗位与培训彩排、改岗位冲突：结束后一律不开放
const addLocked = computed(() => structureLocked.value || isOver.value)

// 报名是否已经截止：截止后还有人没岗位，就不再是「等着分」而是漏排了
const regClosed = computed(  // vuecheck: script-only
  () => ['closed', 'finished', 'vb_pending', 'completed'].includes(act.value?.status))
// 活动办完了：结构与基本信息都是只读
const isOver = computed(
  () => ['finished', 'vb_pending', 'completed'].includes(act.value?.status))
// 活动结束后、提交时长审核前：后端给出 after_finish_open
const finishedEdit = computed(() => isOver.value && !!act.value?.after_finish_open)

/** 活动结束后改了岗位：已确认的时长不会自动跟着变，提示去重算；核准撤销了再提示重新核准。 */
function savedToast(d, text) {
  if (d?.after_finish && d.has_hours) {
    ElMessage.warning(`${text}。请到「时长管理」点击「① 确认正常签退的」，按新设置重算时长`
      + (d.reapproval_required ? '，随后重新核准。' : '。'))
  } else {
    ElMessage.success(text)
  }
}

const unassignedHint = computed(() => (regClosed.value  // vuecheck: script-only
  ? '报名已截止，这些人还在待分配；到「志愿者管理」一键分配或导入排班'
  : '报名时只锁时段，截止后再分配岗位'))

// 统一分配里的「待分配」不是岗位，是装还没安排的人的地方
const realPositions = g => g.positions.filter(p => !p.is_placeholder)

// 岗位设置页上的红色感叹号：这里列出的都是「不处理就会出事」的地方。
// 统一分配在报名期没有岗位是设计如此，不报警；截止后还没建、还有人没分才是漏排。
const treeAlerts = computed(() => {
  if (!posts.value.length && !assignShifts.value.length) {
    return [{ id: 'empty', name: '暂无岗位', text: '学生无法报名，请点击「新建」添加' }]
  }
  return shifts.value.flatMap(g => {
    const real = realPositions(g)
    const alert = text => [{ id: g.id, name: g.name, text }]
    if (!g.needs_assign) {
      // 普通岗位一岗一场，岗位不会缺；缺的是「人报了名却没落在岗位上」
      return g.unassigned_count
        ? alert(`有 ${g.unassigned_count} 人报了名却没有岗位，到「志愿者管理」调岗`)
        : []
    }
    if (!regClosed.value) return []
    if (!real.length) {
      return alert('报名已截止，尚未创建岗位。请在该批次下创建岗位，再到「志愿者管理」'
                   + '一键分配或导入排班。')
    }
    if (!g.unassigned_count) return []
    const room = real.reduce((n, p) => n + Math.max(0, p.quota - p.enrolled), 0)
    return alert(`还有 ${g.unassigned_count} 人在待分配`
      + (room < g.unassigned_count
         ? `，而各岗位空位合计只有 ${room} 个——先加岗位或名额再分配。`
         : '，到「志愿者管理」一键分配或导入排班。'))
  })
})

// 手动补时长时要认得出人：同名同姓靠学号，排在哪儿靠岗位与时段。
// 一个人报了多个岗位也只出现一次，把几段拼在同一行。
const rosterOptions = computed(() => {
  const byStudent = new Map()
  for (const row of roster.value.enrolled || []) {
    const where = `${row.position_name || '待分配'}·${row.time_text}`
            + (row.is_leader ? '·组长' : '')
    const hit = byStudent.get(row.user.student_id)
    if (hit) hit.places.push(where)
    else byStudent.set(row.user.student_id, {
      name: row.user.name, student_id: row.user.student_id, places: [where] })
  }
  return [...byStudent.values()].map(v => ({ ...v, where: v.places.join('、') }))
})
const logs = ref([])
const logsLoading = ref(false)

/** 变更记录：切到这一页才拉（见 watch(tab) 与 loadAll 里的直达分支）。 */
async function loadLogs() {
  logsLoading.value = true
  try {
    const d = await api.get(
      `/api/staff/audit-logs?activity_id=${activityId}&size=50`)
    logs.value = d.items || []
  } finally { logsLoading.value = false }
}
// 口径同 models.Enrollment 的 cancel_type；空串是负责人那边取消的。
// 从候补里退出的也记 normal，后端按人员变动流水另给 quit_queue
const cancelType = x => x.quit_queue ? '退出候补' : ({ normal: '退选', locked: '确认后退出', expired: '确认超时',
                           abandoned: '放弃候补', rejected: '未录取',
                           unfilled: '未能递补',
                           not_chosen: '未选中',
                           merged: '账号转接时作废' }[x.cancel_type] || '取消')

let activityId = ''

async function loadAll() {
  loading.value = true
  loadError.value = ''
  try {
    // 活动不存在、或者这个人不共管它：两种情况给同一张「找不到」页，
    // 别让后面每个接口各弹一次 403
    let d = null
    try {
      d = await api.get(`/api/activities/${activityId}`, { silent: true })
    } catch { /* 下面统一处理 */ }
    if (!d?.manager) {
      notFound.value = true
      return
    }
    // 名单先取好再赋给 act：页面在刷新时不卸掉，act 一换就按新数据渲染，
    // 名单没到的话依赖名单的地方会读到 undefined
    await refreshRoster()
    act.value = d
    // 手动加/扣时长的服务日期默认落在活动服务的那天：时长多是事后统一录进来，
    // 空着的话每录一条都要自己挑一次日历
    if (mhDateFor !== activityId) {
      mhDateFor = activityId
      mh.value.date = serviceDateOf(d)
    }
    // 默认页签：发布后进概览；未发布进岗位设置，补记录活动没有岗位设置，进名单导入
    const fallback = d.recruit_mode === 'record' ? 'records' : 'tree'
    if (!tab.value) tab.value = isPublic.value ? 'overview' : fallback
    if (d.recruit_mode === 'record' && ['tree', 'roster', 'checkin'].includes(tab.value)) {
      tab.value = 'records'
    }
    if (tab.value === 'overview' && !isPublic.value) tab.value = fallback
    // 弹窗里的表要等打开才加载，题数得自己先问一句，按钮上要写
    formCount.value = (await api.get(
      `/api/staff/activities/${activityId}/form`)).questions.length
    await loadManagers()
    loadAppeals()      // 标签上的红点要一进页面就在，不能等切到那一页才知道
    // ?tab=hours 这类直达：watch(tab) 不会触发，切过去才加载的那几页要在这里
    // 补上——时长页的核准按钮要拿申诉截止时间的默认值，签收页要有批次列表
    if (tab.value === 'hours') hoursPreview(true)
    if (tab.value === 'acks') loadBatches()
    if (tab.value === 'logs') loadLogs()
    loadApproval()
  } catch (e) {
    loadError.value = e.message || '加载失败'
  } finally {
    loading.value = false
  }
}

const shifts = computed(() => act.value?.shifts || [])

/** 拉平的场次清单：主场次 + 各自挂着的培训/彩排，整体按开始时间排，
 * 同一时间按名称排。
 *
 * 详情接口只在顶层给主场次，培训/彩排嵌在 attached 里。签到码要能给培训场次
 * 生成——hours_mode 是「按签到计」的培训，签不了到就没时长。签到面板的大屏
 * 下拉、签到对象都按这个顺序列：现场找的是「下一场是哪个」，培训统一放在
 * 最后的话，13:00 的彩排会排在 17:00 的岗位后面。
 */
const allShifts = computed(() => [
  ...shifts.value.map(g => ({
    id: g.id, name: g.name, kind: g.kind, kind_label: g.kind_label,
    hours_mode: g.hours_mode, mode: g.mode,
    time_text: g.time_text, start_time: g.start_time, end_time: g.end_time,
    periods: g.periods || [],
    positions: g.positions || [] })),
  ...(act.value?.trainings || []).map(a => ({
    id: a.id, name: a.name, kind: a.kind, kind_label: a.kind_label,
    hours_mode: a.hours_mode,
    time_text: a.time_text, start_time: a.start_time, end_time: a.end_time,
    periods: a.periods || [],
    // 培训/彩排自己不设岗位（用 applies_to_positions 圈人），只能统一签到
    positions: [] })),
].sort((a, b) => String(a.start_time || '').localeCompare(String(b.start_time || ''))
  || a.name.localeCompare(b.name, 'zh-CN')))

// —— 岗位清单 ——
/** 普通岗位：各自带一个场次（一岗一场），平铺成一条条岗位。
 *
 * 场次按开始时间排好了（见活动详情接口），所以这份清单就是按第一个时段的
 * 开始时间排的。带着 g 是为了「有人报了名却没落在岗位上」那个计数——它算在
 * 场次那一层；岗位自己的时段、计时、暂停与锁定状态都在 p.shift 上。
 */
const posts = computed(() => shifts.value
  .filter(g => !g.needs_assign)
  .flatMap(g => g.positions.filter(p => !p.is_placeholder).map(p => ({ g, p }))))
// 统一分配：先报名、截止后再分具体岗位的那几批
const assignShifts = computed(() => shifts.value.filter(g => g.needs_assign))

/** 岗位设置那张表的行，按开始时间排（场次本身已按开始时间排好）。
 * kind：post 普通岗位；assign 一批报名后统一分配；slot 统一分配下分好的岗位，
 * 紧跟在它那一批后面、缩进显示。st 是管暂停与锁定的那个场次。 */
const postRows = computed(() => {
  const rows = []
  for (const g of shifts.value) {
    if (!g.needs_assign) {
      for (const p of g.positions.filter(x => !x.is_placeholder)) {
        rows.push({ kind: 'post', key: p.id, g, p, st: p.shift, name: p.name,
                    typeText: '报名即选岗位', timeText: p.shift.time_text,
                    place: p.location || act.value.location || '地点待定',
                    countText: `${p.enrolled} / ${p.quota}`,
                    reqText: p.requirement_desc === '不限' ? '' : p.requirement_desc,
                    training: trainingText(p), tags: postTags(g, p) })
      }
      continue
    }
    rows.push({ kind: 'assign', key: g.id, g, st: g, name: g.name,
                typeText: '报名后统一分配', timeText: g.time_text,
                place: act.value.location || '地点待定',
                countText: `${g.enrolled} / 上限 ${g.capacity}`,
                reqText: g.requirement_desc === '不限' ? '' : g.requirement_desc,
                training: '', tags: assignTags(g) })
    for (const p of realPositions(g)) {
      rows.push({ kind: 'slot', key: p.id, g, p, st: g, name: p.name,
                  typeText: `分到的岗位（${g.name}）`, timeText: '',
                  place: p.location || act.value.location || '地点待定',
                  countText: `${p.enrolled} / ${p.quota}`,
                  reqText: p.requirement_desc === '不限' ? '' : p.requirement_desc,
                  training: trainingText(p), tags: p.needs_leader ? [{ text: '设组长', type: 'warning' }] : [] })
    }
  }
  return rows
})
// —— 勾选与批量修改 ——
// 记 key 不记行：刷新后行是新对象，批量弹窗要拿到的是最新的岗位
const pickedKeys = ref([])  // vuecheck: script-only（模板只通过 editRows、toggleRows 读）
const pickedRows = computed(  // vuecheck: script-only（同上）
  () => postRows.value.filter(r => pickedKeys.value.includes(r.key)))
// 批量修改改的是岗位字段：统一分配那一行是一批，不是岗位
const editable = row => row.kind !== 'assign'
const editRows = computed(() => pickedRows.value.filter(editable))
// 批量暂停与确认落在场次上，口径同每行的单个按钮：普通岗位和一批统一分配各一行；
// 分到的岗位（slot）跟着它那一批走，单个操作里也没有它自己的开关
const toggleRows = computed(() => pickedRows.value.filter(r => r.kind !== 'slot'))
const toggleBusy = ref('')
const batchDlg = ref(false)
const aiOn = ref(false)
const aiDraft = ref(null)
const aiRevise = ref(null)
const postTable = ref(null)
const postCards = ref(null)
function onPick(rows) { pickedKeys.value = rows.map(r => r.key) }
/** 已勾的岗位，把同名的其他时段也勾上：同名岗位一般是同一份安排分几个时段招人 */
function pickSameName() {
  const names = new Set(editRows.value.map(r => r.name))
  const targets = postRows.value.filter(r => editable(r) && names.has(r.name))
  if (postCards.value) postCards.value.setPicked(targets.map(r => r.key))
  for (const r of targets) postTable.value?.toggleRowSelection(r, true)
}
function afterBatch(d) {
  if (d?.after_finish) savedToast(d, `已修改 ${d.updated} 个岗位`)
  postTable.value?.clearSelection()
  postCards.value?.setPicked([])
  pickedKeys.value = []
  loadAll()
}
function trainingText(p) {
  const parts = []
  if (p.training_note) parts.push(p.training_note)
  const att = attachedOf(p)
  if (att.length) parts.push(`培训/彩排：${att.map(t => `${t.kind_label}「${t.name}」`).join('、')}`)
  return parts.join('；')
}
function lockTags(st) {
  const out = []
  if (st.enroll_paused) out.push({ text: '暂停报名', type: 'warning' })
  if (st.locked) out.push({ text: '名单已确认', type: 'info', effect: 'light' })
  else if (st.lock_hours) out.push({ text: `开场前 ${st.lock_hours} 小时确认名单`, type: 'info' })
  return out
}
// —— 岗位冲突 ——
/** 与这一场设了冲突的岗位名（同名的带时段，后端拼好） */
const conflictNames = g => (g?.conflicts_with || []).map(c => c.label).join('、')
const sdConflicts = computed(() => conflictNames(
  shifts.value.find(g => g.id === sdData.value?.shift_id)))
// 每一对在两头各出现一次
const conflictCount = computed(() =>
  shifts.value.reduce((n, g) => n + (g.conflicts_with?.length || 0), 0) / 2)
/** 岗位名下面的短标签：只写「有冲突」，和谁冲突放在悬停提示里，手机上点一下看 */
function conflictTag(g) {
  if (!g.conflicts_with?.length) return []
  const tip = `不能与以下岗位同时报名：${conflictNames(g)}`
  return [{ text: '有冲突', type: 'danger', tip,
            onClick: () => ElMessage({ message: tip, type: 'info', duration: 5000 }) }]
}
const conflictDlg = ref({ visible: false, loading: false, saving: false,
                          options: [], pairs: [], auto: [], a: '', b: '' })
const conflictLabel = id =>
  conflictDlg.value.options.find(o => o.shift_id === id)?.label || '（已删除的岗位）'
function takeConflicts(view) {
  Object.assign(conflictDlg.value, { options: view.options, pairs: view.pairs,
                                     auto: view.auto, a: '', b: '' })
}
async function openConflicts() {
  conflictDlg.value.visible = true
  conflictDlg.value.loading = true
  try {
    takeConflicts(await api.get(`/api/staff/activities/${activityId}/shift-conflicts`))
  } catch (e) {
    ElMessage.error(e.message)
    conflictDlg.value.visible = false
  } finally {
    conflictDlg.value.loading = false
  }
}
const samePair = (r, a, b) => (r.a === a && r.b === b) || (r.a === b && r.b === a)
function addConflict() {
  const d = conflictDlg.value
  if (!d.a || !d.b) return ElMessage.warning('请选好两个岗位')
  if (d.a === d.b) return ElMessage.warning('同一个岗位不能和自己冲突')
  if (d.pairs.some(r => samePair(r, d.a, d.b))) return ElMessage.warning('这两个岗位已经设过冲突')
  if (d.auto.some(r => samePair(r, d.a, d.b))) {
    return ElMessage.warning('这两个岗位时段重叠，本来就不能同时报，不用再设')
  }
  d.pairs.push({ a: d.a, b: d.b, both_count: 0 })
  d.a = ''
  d.b = ''
}
function removeConflict(r) {
  conflictDlg.value.pairs = conflictDlg.value.pairs.filter(x => x !== r)
}
async function saveConflicts() {
  const d = conflictDlg.value
  d.saving = true
  try {
    takeConflicts(await api.put(`/api/staff/activities/${activityId}/shift-conflicts`,
                                { pairs: d.pairs.map(r => [r.a, r.b]) }))
    ElMessage.success('岗位冲突已保存，只对之后的报名生效')
    d.visible = false
    await loadAll()
  } catch (e) {
    ElMessage.error(e.message)
  } finally {
    d.saving = false
  }
}

function postTags(g, p) {
  const out = conflictTag(g)
  const st = p.shift
  if (st.periods.length > 1) out.push({ text: `共 ${st.periods.length} 个时段 · 需全部参加`, type: 'warning' })
  if (p.needs_leader) out.push({ text: '设组长', type: 'warning' })
  if (payByPosition.value && p.pay_optional) out.push({ text: '可选劳务', type: 'info' })
  if (st.flexible_time) out.push({ text: '时间灵活·可多次签到', type: 'success' })
  if (st.hours_mode !== 'checkin') out.push({ text: HOURS_LABEL[st.hours_mode], type: 'info' })
  // 报了名却没落在岗位上的人（管理员补录留下的）：当场看见，到「志愿者管理」调岗
  if (g.unassigned_count) out.push({ text: `${g.unassigned_count} 人没有岗位`, type: 'danger', effect: 'dark' })
  return out.concat(lockTags(st))
}
function assignTags(g) {
  const out = conflictTag(g)
  if (g.flexible_time) out.push({ text: '时间灵活·可多次签到', type: 'success' })
  if (!realPositions(g).length) out.push({ text: '岗位后续再创建', type: 'info' })
  // 报名期人人待分配是常态；截止后还剩人就是漏排
  if (g.unassigned_count) {
    out.push({ text: `${g.unassigned_count} 人待分配`, type: regClosed.value ? 'danger' : 'warning',
               effect: regClosed.value ? 'dark' : 'plain', tip: unassignedHint.value })
  }
  return out.concat(lockTags(g))
}

/** 同名的几条岗位合成一个「岗位」：培训/彩排按它一次圈上所有时段。 */
const roles = computed(() => {
  const by = new Map()
  for (const { g, p } of posts.value) {
    if (!by.has(p.name)) by.set(p.name, { name: p.name, slots: [] })
    by.get(p.name).slots.push({ g, p })
  }
  return [...by.values()]
})
/** 这条岗位的人要去的培训/彩排：圈了它的，加上不圈岗位的（全体都去） */
const attachedOf = p => (act.value?.trainings || [])
  .filter(t => !t.applies_to_positions.length
    || t.applies_to_positions.includes(p.id))

// 有人候补转正待本人确认：页签上挂个叹号，看的是整个活动，不随筛选变
const promoPending = computed(
  () => (roster.value.waitlist || []).some(w => w.status === 'pending_confirm'))
// 已经确认下来的时长条数（手动补录的也在各自那一笔里）：有账才谈得上核准
const confirmedCount = computed(() => hours.value.filter(h => h.confirmed).length)
// 还有没确认的正常签退记录：没有时「确认正常签退的」点了也不会变，按钮灰掉
const normalUnconfirmed = computed(() => hours.value.some(
  h => !h.confirmed && !h.pending && !h.auto_checkout))
// 核准按钮为什么不能点；空串 = 能点。没有任何时长的活动也能核准，核准即完成
const approveBlock = computed(() => {
  // 时长还没取回来时 hours 是空的，这时放行就会被当成「没有时长、直接完成」
  if (!hoursState.value.items) return '正在加载时长'
  if (act.value?.status !== 'finished') return '活动结束后才能核准'
  if (hours.value.length && !confirmedCount.value) return '请先确认时长'
  return ''
})
// 时长流程走到第几步：1 确认、2 核准、3 提交审核，那一步的按钮用实心主色
const hoursStep = computed(() => {
  if (!isRecord.value && hours.value.some(h => !h.confirmed)) return 1
  return hoursState.value.approved_at ? 3 : 2
})

// —— 时段 ——
// PeriodEditor 下面那句说明：一条岗位的几个时段是「同一批人全部要来」，
// 这一点要在填的时候就说清楚，不然会被当成「几个班次任选其一」
const POST_PERIOD_TIP = '所有时段同一批志愿者，如果是分别招募，可以复制为多个岗位。'
const ASSIGN_PERIOD_TIP = '报名这一批的人，下面每个时段都要来；'
  + '志愿时长按实际签到签退计算。'
const emptyPeriod = () => ({ start_time: '', end_time: '' })
const periodCopy = p => ({ start_time: p.start_time, end_time: p.end_time })

/** 时段填全了没有；返回空串是没问题。 */
function badPeriods(list) {
  if (!list?.length) return '请至少填写一个服务时段'
  for (const p of list) {
    if (!p.start_time || !p.end_time) return '请把每个时段的起止时间填完整'
    if (new Date(p.end_time) <= new Date(p.start_time)) {
      return '时段的结束时间要晚于开始时间'
    }
  }
  return ''
}

const emptyGroup = () => ({
  name: '', periods: [emptyPeriod()], capacity: 10, note: '',
  waitlist_quota: 3, lock_hours: rules.lock_hours_default, flexible_time: false,
  hours_mode: 'checkin', campusReq: [], stageReq: [],
})

/** 编辑一批「统一分配」。新建走 openPost(null) 再在弹窗顶部切类型。 */
function openShift(g) {
  positionDlg.value = { visible: true, editing: g, kind: 'assign', groupId: '',
                        copyFrom: '' }
  stationForm.value = emptyStation()
  groupForm.value = {
    name: g.name,
    periods: (g.periods || [emptyPeriod()]).map(periodCopy),
    capacity: g.capacity, note: g.note,
    waitlist_quota: g.waitlist_quota ?? 3,
    lock_hours: g.lock_hours ?? rules.lock_hours_default,
    flexible_time: !!g.flexible_time,
    hours_mode: g.hours_mode || 'checkin',
    campusReq: g.requirement_tags?.校区 || [],
    stageReq: g.requirement_tags?.学段 || [],
  }
  initPositionMore()
}
const screened = computed(() => act.value?.recruit_mode === 'screened')
// 时间灵活时一人可以签好几次到，「按时段总长固定计」会把每次都算成一整场
const flexibleFixed = computed(() => groupForm.value.flexible_time
  && groupForm.value.hours_mode === 'fixed')
const postFlexibleFixed = computed(() => stationForm.value.flexible_time
  && stationForm.value.hours_mode === 'fixed')
/** 保存一批统一分配。 */
async function saveShift() {
  const f = groupForm.value
  if (!f.name?.trim()) return ElMessage.warning('请填写名称')
  const bad = badPeriods(f.periods)
  if (bad) return ElMessage.warning(bad)
  savingGroup.value = true
  try {
    const body = {
      // 这个对话框只管统一分配；分工清楚的直接建岗位（岗位自带时段）
      name: f.name, capacity: f.capacity, mode: 'assign', note: f.note,
      waitlist_quota: f.waitlist_quota ?? 3, lock_hours: f.lock_hours ?? rules.lock_hours_default,
      flexible_time: !!f.flexible_time,
      // 时间灵活一人签好几轮到，固定计时会把每轮都算成一整场
      hours_mode: flexibleFixed.value ? 'checkin' : (f.hours_mode || 'checkin'),
      periods: f.periods,
      requirement_tags: scopeTags(f.campusReq, f.stageReq),
    }
    const ed = positionDlg.value.editing
    let d = null
    if (ed) {
      d = await api.patch(`/api/staff/shifts/${ed.id}`, body)
    } else {
      await api.post(`/api/staff/activities/${activityId}/shifts`, body)
    }
    savedToast(d, '已保存（操作留痕）')
    positionDlg.value.visible = false
    loadAll()
  } catch (e) { revealMoreFor(e?.message) /* 错误提示由 api 层统一弹出 */ } finally {
    savingGroup.value = false
  }
}
async function delShift(g) {
  try {
    await api.del(`/api/staff/shifts/${g.id}`, { silent: true })
  } catch (e) {
    if (e.status !== 409 || !String(e.message).includes('需强制执行')) {
      ElMessage.error(e.message || '删除失败')
      return
    }
    try {
      await ElMessageBox.confirm(e.message + '，是否强制删除？', '确认', { type: 'warning' })
    } catch {
      return
    }
    await api.del(`/api/staff/shifts/${g.id}?force=1`)
  }
  ElMessage.success('已删除')
  loadAll()
}

// —— 复制岗位 ——
/** 复制一条普通岗位到另一个时段：一条岗位的几个时段是同一批人全部要来，
 *  要换人就复制成另一条岗位，这是那条快捷方式。 */
function openCopyPost(p) {
  copyDlg.value = { visible: true, source: p, name: p.name,
                    periods: (p.shift.periods || []).map(periodCopy), busy: false }
}

async function saveCopyPost() {
  const d = copyDlg.value
  if (!d.name.trim()) return ElMessage.warning('请填写岗位名称')
  const bad = badPeriods(d.periods)
  if (bad) return ElMessage.warning(bad)
  d.busy = true
  try {
    const r = await api.post(`/api/staff/posts/${d.source.id}/copy`,
                             { name: d.name.trim(), periods: d.periods })
    ElMessage.success(`已复制出岗位「${d.name.trim()}」`)
    // 同组岗位时段不一致：照常保存，提醒一句组长可能顾不全
    if (r.warning) ElMessage.warning(r.warning)
    d.visible = false
    loadAll()
  } finally { d.busy = false }
}


// —— 岗位 CRUD ——
// 保存后从新数据里找回这个岗位，好让材料上传框接着用
function findPosition(id) {
  for (const g of shifts.value) {
    const hit = (g.positions || []).find(p => p.id === id)
    if (hit) return hit
  }
  return null
}

// —— 时长认定 ——
const HOURS_HINT = {
  fixed: '志愿者扫码签到，不要求签退，时长直接按服务时段的总长计。',
  checkin: '按签到签退时间记时长。',
  none: '不计志愿时长，不建议选择。',
}
// 列表与详情里只写短名，长说明在上面
const HOURS_LABEL = { fixed: '固定计时', checkin: '扫码计时', none: '不计时长' }

// —— 培训 / 彩排 ——
const attDlg = ref({ visible: false, editing: null, busy: false })
const attForm = ref({})

// 培训对话框里「按岗位勾上同名岗位的所有时段」
const roleChecked = r => r.slots.every(x => attForm.value.applies_to_positions?.includes(x.p.id))
function toggleRole(r) {
  const ids = r.slots.map(x => x.p.id)
  const cur = attForm.value.applies_to_positions
  attForm.value.applies_to_positions = roleChecked(r)
    ? cur.filter(i => !ids.includes(i))
    : [...new Set([...cur, ...ids])]
}

/** 打开培训/彩排对话框。s：编辑哪一场；preset：新建时预先勾上的岗位（岗位卡片上的「加培训」） */
function openAttached(s, preset = []) {
  attDlg.value = { visible: true, editing: s, busy: false }
  attForm.value = s ? {
    kind: s.kind, name: s.name, location: s.location, note: s.note || '',
    periods: (s.periods || [emptyPeriod()]).map(periodCopy),
    applies_to_positions: [...s.applies_to_positions],
    hours_mode: s.hours_mode,
    pay_optional: !!s.pay_optional, pay_note: s.pay_note || '',
  } : { kind: 'rehearsal', name: '', location: '', note: '',
        periods: [emptyPeriod()],
        applies_to_positions: [...preset], hours_mode: 'fixed',
        pay_optional: false, pay_note: '' }
}

async function saveAttached() {
  const f = attForm.value
  if (!f.name?.trim()) return ElMessage.warning('请填写名称')
  const bad = badPeriods(f.periods)
  if (bad) return ElMessage.warning(bad)
  const pay = payByPosition.value && f.pay_optional
  if (pay && !f.pay_note?.trim()) return ElMessage.warning('请填写劳务备注')
  attDlg.value.busy = true
  try {
    const body = {
      name: f.name, kind: f.kind, location: f.location, note: f.note || '',
      applies_to_positions: f.applies_to_positions,
      hours_mode: f.hours_mode,
      periods: f.periods,
      // 别的报酬方式下这一项不显示，原样发回，切回按岗位分别选择时照旧生效
      pay_optional: f.pay_optional,
      pay_note: f.pay_optional ? f.pay_note : '',
    }
    if (attDlg.value.editing) {
      const d = await api.patch(`/api/staff/shifts/${attDlg.value.editing.id}`, body)
      if (d?.after_finish) savedToast(d, '已保存')
      else ElMessage.success('已保存；已报名的志愿者会自动带上这一场')
    } else {
      await api.post(`/api/staff/activities/${activityId}/shifts`, body)
      ElMessage.success('已保存；已报名的志愿者会自动带上这一场')
    }
    attDlg.value.visible = false
    loadAll()
  } finally { attDlg.value.busy = false }
}

// 时长表里志愿者本人那一格：确认了没、哪部分记志愿时长、哪部分按劳务
const VolunteerSide = (props) => {
  const r = props.row
  if (!r.volunteer_confirmed_at) return h('span', { class: 'dim' }, '未表态')
  return h(ElTag, { size: 'small', effect: 'plain',
                    type: r.pay_hours > 0 ? 'warning' : 'success' },
           () => `已确认 · ${r.reward_label}`)
}

// —— 急招置顶 ——
const pinBusy = ref(false)
async function togglePin() {
  pinBusy.value = true
  try {
    const d = await api.post(`/api/staff/activities/${activityId}/pin`,
                             { pinned: !act.value.pinned })
    ElMessage.success(d.pinned ? '已置顶，广场上会标「急招」，报名截止时自动取消' : '已取消置顶')
    await loadAll()
  } finally { pinBusy.value = false }
}

// —— 活动招募：文案 + 二维码 ——
const shareUrl = computed(() => pageUrl(`/activity/${activityId}`))

async function copyShare() {
  try {
    await navigator.clipboard.writeText(shareUrl.value)
    ElMessage.success('链接已复制')
  } catch {
    ElMessage.warning('浏览器不允许自动复制，请手动选中复制')
  }
}

// —— 招募文案 ——
const posterDlg = ref({ visible: false, text: '' })

async function openPoster() {
  // base 同二维码：文案里的报名链接用管理者此刻打开的站点地址
  const d = await api.get(`/api/staff/activities/${activityId}/poster?base=${qrBase()}`)
  posterDlg.value = { visible: true, text: d.text }
}

/** 二维码存成 PNG：微信群里发不了 SVG。白底、600 像素见方，打印也够清楚。 */
async function downloadQrPng() {
  const svg = await (await fetch(`/api/activities/${activityId}/qr.svg?base=${qrBase()}`)).text()
  const img = new Image()
  img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg)
  await img.decode()
  const size = 600
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')
  ctx.fillStyle = '#fff'
  ctx.fillRect(0, 0, size, size)
  ctx.drawImage(img, 0, 0, size, size)
  canvas.toBlob(blob => {
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `${act.value.title}-报名二维码.png`
    a.click()
    setTimeout(() => URL.revokeObjectURL(a.href), 1000)
  }, 'image/png')
}

async function copyPoster() {
  try {
    await navigator.clipboard.writeText(posterDlg.value.text)
    ElMessage.success('已复制，可以直接粘到群里')
  } catch {
    // 非 https 环境拿不到剪贴板：退回选中文本，让用户自己 Ctrl+C
    document.querySelector('.recruit-text textarea')?.select()
    ElMessage.warning('浏览器不允许自动复制，已全选，请按 Ctrl+C')
  }
}

// 从岗位设置的「学习材料」跳到「活动资料」页签，只看对这个岗位可见的
const libraryPost = ref('')
function openLibraryFor(positionId) {
  libraryPost.value = positionId
  positionDlg.value.visible = false
  tab.value = 'library'
}

/** 暂停 / 恢复报名。暂停期间名单不动：不收新报名，候补也不顶上，
 *  恢复时按候补顺序补齐空位。
 *
 *  kind 决定调哪组接口：posts 是普通岗位（开关落在它自己那一场上，状态看
 *  p.shift），shifts 是一批统一分配，positions 是统一分配下的分配岗位。
 *  点完只改这一行的状态，不重拉整页：七十多个岗位的活动重拉一次要两秒。 */
async function togglePause(kind, item, paused) {
  const d = await api.post(`/api/staff/${kind}/${item.id}/pause`, { paused })
  reopenedMessage(d, paused ? `已暂停「${item.name}」的报名，期间候补不会顶上`
                            : `已恢复「${item.name}」的报名`)
  patchShift(kind === 'posts' ? item.shift_id : item.id, { enroll_paused: d.paused })
  if (d.promoted) refreshRoster()
}

/** 确认 / 取消确认名单，kind 同 togglePause。确认前说清楚它意味着什么 */
const LOCK_CONFIRM = '确认名单后仍接受报名，候补照常自动转正；此后退出岗位的志愿者会被记录一次。'
async function toggleLock(kind, item, locked) {
  if (locked) {
    try {
      await ElMessageBox.confirm(LOCK_CONFIRM, `确认「${item.name}」的名单`,
                                 { confirmButtonText: '确认', type: 'warning' })
    } catch { return }
  }
  const d = await api.post(`/api/staff/${kind}/${item.id}/lock`, { locked })
  ElMessage.success(locked ? `已确认「${item.name}」的名单` : `已取消「${item.name}」的名单确认`)
  patchShift(kind === 'posts' ? item.shift_id : item.id,
             { list_locked: locked, locked: d.locked })
}

/** 把暂停、确认的新状态写回页面上的那一场：统一分配的状态在场次上，
 *  普通岗位的在 p.shift 上（同一场的副本），两处一起改 */
function patchShift(shiftId, fields) {
  const g = shifts.value.find(x => x.id === shiftId)
  if (!g) return
  Object.assign(g, fields)
  for (const p of g.positions || []) if (p.shift) Object.assign(p.shift, fields)
}

/** 批量暂停 / 恢复勾选的岗位，完了一句话汇总 */
async function batchPause(paused) {
  const rows = toggleRows.value
  toggleBusy.value = paused ? 'pause' : 'resume'
  let d
  try {
    d = await api.post(`/api/staff/activities/${activityId}/pause-batch`,
                       { paused, shift_ids: [...new Set(rows.map(r => r.g.id))] })
  } finally { toggleBusy.value = '' }
  for (const x of d.items) patchShift(x.id, { enroll_paused: x.paused })
  const done = paused
    ? `已暂停 ${d.shifts} 个岗位` + (d.already ? `，其中 ${d.already} 个原本就在暂停` : '')
    : `已恢复 ${d.shifts} 个岗位` + (d.already ? `，其中 ${d.already} 个原本就没暂停` : '')
  reopenedMessage(d, done)
  if (d.promoted) refreshRoster()
}

/** 批量确认 / 取消确认名单；确认前的提示同单个确认 */
async function batchLock(locked) {
  const rows = toggleRows.value
  const ids = [...new Set(rows.map(r => r.g.id))]
  if (locked) {
    try {
      await ElMessageBox.confirm(LOCK_CONFIRM, `确认 ${ids.length} 个岗位的名单`,
                                 { confirmButtonText: '确认', type: 'warning' })
    } catch { return }
  }
  toggleBusy.value = locked ? 'lock' : 'unlock'
  let d
  try {
    d = await api.post(`/api/staff/activities/${activityId}/lock-batch`,
                       { locked, shift_ids: ids })
  } finally { toggleBusy.value = '' }
  for (const x of d.items) patchShift(x.id, { list_locked: x.list_locked, locked: x.locked })
  ElMessage.success(locked
    ? `已确认 ${d.shifts} 个岗位的名单` + (d.already ? `，其中 ${d.already} 个原本就已确认` : '')
    : `已取消 ${d.shifts} 个岗位的名单确认` + (d.already ? `，其中 ${d.already} 个原本就没确认` : ''))
}

/** 恢复报名之后：补上了几位候补，或者为什么还没补 */
function reopenedMessage(d, done) {
  if (d.hint) ElMessage.warning(`${done}。${d.hint}`)
  else ElMessage.success(d.promoted ? `${done}，${d.promoted} 位候补已转为待确认` : done)
}

/** 「开放选岗」按钮为什么点不了；空串 = 可以点。候补这些页面上数不全的，交给后端判 */
function openPickBlock(g) {
  if (isOver.value) return '活动已结束'
  const real = realPositions(g)
  if (!real.length) return '尚未创建岗位：请先在该批次下创建岗位'
  if (g.unassigned_count) {
    return `待分配里还有 ${g.unassigned_count} 人，先一键分配或手动调岗`
  }
  return ''
}

/** 开放选岗确认框里的话：一个岗位直接转；几个岗位拆成各自的普通岗位 */
function openPickTitle(g) {
  const real = realPositions(g)
  if (real.length > 1) {
    return `「${g.name}」拆成 ${real.length} 个普通岗位（${real.map(p => p.name).join('、')}），`
      + '时段沿用这一批：「待分配」删除，已分好的人跟着各自的岗位，之后新报名的人按各岗位剩余名额自选，候补各排各的。'
  }
  return `「${g.name}」转成一条普通岗位：「待分配」删除，之后新报名的人按它的剩余名额直接报，已分好岗位的人不动。`
}

/** 统一分配排完班，转成普通岗位（几个岗位各成一条），剩余名额让新来的人直接报 */
async function openPick(g) {
  const n = realPositions(g).length
  await api.post(`/api/staff/shifts/${g.id}/open-pick`)
  ElMessage.success(n > 1
    ? `「${g.name}」已拆成 ${n} 个普通岗位，新报名的人按各岗位名额自选`
    : `「${g.name}」已开放选岗，新报名的人按岗位名额自选`)
  loadAll()
}

// 岗位表单的空白一份：普通岗位还要填时段与计时，分配岗位用不到那几项
const emptyStation = () => ({
  name: '', location: '', quota: 2, waitlist_quota: 3, needs_leader: false,
  leader_task: '', leader_count: 1, leader_auto: false,
  attire: 'none', attire_note: '',
  pay_optional: false, pay_note: '',
  group_name: '', group_qr: '',
  genderReq: '', collegeReq: [], campusReq: [], stageReq: [],
  service_task: '', position_requirement: '', training_note: '',
  periods: [emptyPeriod()], lock_hours: rules.lock_hours_default, hours_mode: 'checkin',
  flexible_time: false, note: '',
})

/** 把一个岗位填进表单。时段、计时、自动锁定与备注都在它所属的那一场上。 */
function stationOf(st) {
  const g = st.shift || {}
  return {
    name: st.name, location: st.location, quota: st.quota,
    waitlist_quota: st.waitlist_quota, needs_leader: st.needs_leader,
    leader_task: st.leader_task || '', leader_count: st.leader_count || 1,
    leader_auto: !!st.leader_auto,
    attire: st.attire || 'none', attire_note: st.attire_note || '',
    pay_optional: !!st.pay_optional, pay_note: st.pay_note || '',
    group_name: st.group_name || '', group_qr: st.group_qr || '',
    genderReq: st.requirement_tags?.性别?.[0] || '',   // 存的是 ["女"]，下拉是单选
    collegeReq: st.requirement_tags?.学院 || [],
    campusReq: st.requirement_tags?.校区 || [],
    stageReq: st.requirement_tags?.学段 || [],
    service_task: st.service_task, position_requirement: st.position_requirement || '',
    training_note: st.training_note,
    periods: (g.periods?.length ? g.periods : [emptyPeriod()]).map(periodCopy),
    lock_hours: g.lock_hours ?? rules.lock_hours_default, hours_mode: g.hours_mode || 'checkin',
    flexible_time: !!g.flexible_time, note: g.note || '',
  }
}

/** 新建 / 编辑一条普通岗位：岗位和它的服务时段在同一个对话框里填完。 */
// 两种类型都有的字段：新建时切类型原样带到另一边，其余字段各留各的
const SHARED_KEYS = ['name', 'periods', 'flexible_time', 'lock_hours', 'hours_mode',
                     'waitlist_quota', 'campusReq', 'stageReq', 'note']
/** 新建弹窗顶部切类型：同一个弹窗换一组字段，公共字段带过去。 */
function switchKind(v) {
  const toAssign = v === 'assign'
  const src = toAssign ? stationForm.value : groupForm.value
  const dst = toAssign ? groupForm.value : stationForm.value
  for (const k of SHARED_KEYS) {
    if (src[k] !== undefined) dst[k] = JSON.parse(JSON.stringify(src[k]))
  }
  positionDlg.value.kind = toAssign ? 'assign' : 'post'
}
function openPost(st) {
  positionDlg.value = { visible: true, editing: st, kind: 'post', groupId: '',
                        copyFrom: '' }
  stationForm.value = st ? stationOf(st) : emptyStation()
  groupForm.value = emptyGroup()
  initPositionMore()
}

/** 新建 / 编辑统一分配下的一个分配岗位：时段是整批的，不在这里填。 */
function openStation(st, g) {
  positionDlg.value = { visible: true, editing: st, kind: 'slot', groupId: g.id,
                        copyFrom: '' }
  stationForm.value = st ? stationOf(st) : emptyStation()
  initPositionMore()
}
/** 复制一个分配岗位：把字段预填进「添加分配岗位」弹窗，改完再保存。
 *
 * 不直接落库生成副本：同一批里不允许重名，而且刚复制出来的那份多半要改，
 * 先落库等于在名单上先摆一个半成品。
 */
function copyStation(st, g) {
  openStation(null, g)
  positionDlg.value.copyFrom = st.id      // 学习材料由后端跟着带过来
  stationForm.value = stationOf(st)
  stationForm.value.name = `${st.name} 副本`
  stationForm.value.group_qr = ''          // 岗位群是各岗位自己的群，复制不带
  initPositionMore()
}

async function saveStation() {
  const f = stationForm.value
  if (!f.name?.trim()) return ElMessage.warning('请填写岗位名称')
  if (!f.service_task?.trim()) return ElMessage.warning('请填写服务任务')
  if (f.attire !== 'none' && !f.attire_note?.trim()) {
    return ElMessage.warning('请填写服装备注')
  }
  if (payByPosition.value && f.pay_optional && !f.pay_note?.trim()) {
    revealMore('fi-pay-note')
    return ElMessage.warning('请填写劳务备注')
  }
  if (f.needs_leader && !f.leader_task?.trim()) return ElMessage.warning('请填写组长任务')
  const post = isPost.value
  if (post) {
    const bad = badPeriods(f.periods)
    if (bad) return ElMessage.warning(bad)
  }
  savingStation.value = true
  try {
    const tags = scopeTags(f.campusReq, f.stageReq)
    if (f.genderReq) tags['性别'] = f.genderReq
    if (f.collegeReq?.length) tags['学院'] = f.collegeReq
    const body = {
      name: f.name, quota: f.quota, location: f.location,
      waitlist_quota: f.waitlist_quota, needs_leader: f.needs_leader,
      leader_task: f.needs_leader ? f.leader_task : '',
      leader_count: f.leader_count || 1, leader_auto: f.needs_leader && f.leader_auto,
      attire: f.attire, attire_note: f.attire === 'none' ? '' : f.attire_note,
      pay_optional: !!f.pay_optional, pay_note: f.pay_optional ? f.pay_note : '',
      group_name: f.group_name || '',
      requirement_tags: tags, service_task: f.service_task,
      position_requirement: f.position_requirement || '',
      training_note: f.training_note,
    }
    if (post) {
      Object.assign(body, {
        periods: f.periods, lock_hours: f.lock_hours ?? rules.lock_hours_default,
        // 时间灵活的岗位一人签好几轮到，固定计时会把每轮都算成一整场
        hours_mode: postFlexibleFixed.value ? 'checkin' : f.hours_mode,
        flexible_time: !!f.flexible_time, note: f.note || '',
      })
    }
    const group = post ? 'posts' : 'positions'
    const ed = positionDlg.value.editing
    if (ed) {
      const d = await api.patch(`/api/staff/${group}/${ed.id}`, body)
      savedToast(d, '已保存')
      // 同组岗位时段不一致：保存照常，提醒一句组长可能顾不全
      if (d.warning) ElMessage.warning(d.warning)
      positionDlg.value.visible = false
      await saveGroupQr(ed.id, ed.group_qr || '', f.group_qr || '')
      await loadAll()
    } else {
      const d = post
        ? await api.post(`/api/staff/activities/${activityId}/posts`, body)
        : await api.post(`/api/staff/shifts/${positionDlg.value.groupId}/positions`,
                         { ...body, copy_from: positionDlg.value.copyFrom || '' })
      ElMessage.success('岗位已创建')
      if (d.warning) ElMessage.warning(d.warning)
      positionDlg.value.visible = false
      await saveGroupQr(d.id, '', f.group_qr || '')
      await loadAll()
    }
  } catch (e) { revealMoreFor(e?.message) /* 报错提示由 api 层弹出 */ } finally {
    savingStation.value = false
  }
}

// —— 岗位群二维码 ——
// 码存的是文件编号，图要鉴权，带凭据取回来（见 composables/authedImage）
const groupQrUploading = ref(false)
const groupQrSrc = useQrImage(() => stationForm.value.group_qr)
async function uploadGroupQr({ file }) {
  groupQrUploading.value = true
  try {
    stationForm.value.group_qr = await uploadImage(file)
    ElMessage.success('二维码已上传')
  } catch (e) {
    ElMessage.error(e.message || '上传失败')
  } finally { groupQrUploading.value = false }
}
/** 岗位存好之后再存岗位群码：它不进「保存并发布」的变更汇总，单独一个接口。
 *  第一次填码或换码、岗位上已经有人时，问一句要不要通知他们。 */
async function saveGroupQr(positionId, before, after) {
  if (before === after) return
  const d = await api.put(`/api/staff/positions/${positionId}/group-qr`,
                          { group_qr: after })
  if (!d.changed || !d.enrolled) return
  try {
    await ElMessageBox.confirm(
      `岗位群二维码已更新，是否通知该岗位已报名的 ${d.enrolled} 人加入岗位群？`,
      '通知已报名的志愿者',
      { confirmButtonText: '通知', cancelButtonText: '暂不通知', type: 'info' })
  } catch { return }
  const r = await api.post(`/api/staff/positions/${positionId}/group-qr/notify`)
  ElMessage.success(`已通知 ${r.sent} 人`)
}

/** 删一条普通岗位，连它自己那一场一起删。有人报了名要再确认一次。 */
async function delPost(st) {
  try {
    await api.del(`/api/staff/posts/${st.id}`, { silent: true })
  } catch (e) {
    if (e.status !== 409 || !String(e.message).includes('需强制执行')) {
      ElMessage.error(e.message || '删除失败')
      return
    }
    try {
      await ElMessageBox.confirm(e.message + '，是否强制删除？', '确认', { type: 'warning' })
    } catch {
      return
    }
    await api.del(`/api/staff/posts/${st.id}?force=1`)
  }
  ElMessage.success('已删除')
  loadAll()
}

async function delStation(st) {
  await api.del(`/api/staff/positions/${st.id}`)
  ElMessage.success('已删除')
  loadAll()
}

// —— 基本信息 ——
onMounted(async () => {
  activityId = route.params.id
  loadRules()
  // 学院选项与招募范围同源：从已有用户档案汇总，不用 constants 里的演示清单
  const [c, cl] = await Promise.all([api.get('/api/auth/constants'),
                                     api.get('/api/staff/colleges')])
  modes.value = c.recruit_modes
  aiOn.value = !!c.ai_enabled
  colleges.value = cl.colleges || []
  campuses.value = c.campuses || []
  stages.value = c.stages || []
  loadAll()
})

// 同一路由换 id 时组件会被复用，不重新拉数据的话页面还停在上一个活动上
watch(() => route.params.id, (id) => {
  if (!id || id === activityId) return
  activityId = id
  notFound.value = false
  // 清掉上一个活动，让整页 loading 出来：不然加载期间显示的还是上一个活动
  act.value = null
  roster.value = { enrolled: [], waitlist: [], cancelled: [],
                   positions: [], shifts: [], roster_changes: [] }
  rosterPositions.value = []      // 上一个活动的岗位 id 在这一个里不存在
  rosterDay.value = ''
  loadAll()
})

watch(editBase, (v) => {
  if (v && act.value) {
    baseForm.value = activityToForm(act.value)
    baseRange.value = [
      act.value.reg_start ? new Date(act.value.reg_start.replace(' ', 'T')) : '',
      act.value.reg_end ? new Date(act.value.reg_end.replace(' ', 'T')) : '',
    ]
  }
})

async function saveBase(keepOutsiders = false) {
  const err = validateActivity(baseForm.value, baseRange.value)
  if (err) return ElMessage.warning(err)
  savingBase.value = true
  try {
    const d = await api.patch(`/api/staff/activities/${activityId}`,
                              { ...activityBody(baseForm.value, baseRange.value),
                                keep_outsiders: keepOutsiders },
                              { skipErrorToast: true })
    if (!payChangedToast(d)) {
      ElMessage.success(isPublic.value && !act.value.editing && !isOver.value
        ? '已保存，变更将推送提醒志愿者' : '已保存')
    }
    editBase.value = false
    loadAll()
  } catch (e) {
    if (e.data?.code === 'OUTSIDERS_ENROLLED') return askKeepOutsiders(e.data.outsiders)
    ElMessage.error(e.message)
  } finally {
    savingBase.value = false
  }
}

// 缩小招募范围碰到已报名的范围外志愿者：不自动退任何人，让管理者决定
async function askKeepOutsiders(outsiders) {
  const names = outsiders.map(o => `${o.name}（${o.student_id}，${o.reason}）`).join('\n')
  try {
    await ElMessageBox.confirm(
      `以下 ${outsiders.length} 位已报名的志愿者不在新的招募范围内：\n${names}\n\n`
      + '选「仍然修改」会保留他们的报名；或先到「志愿者管理」处理后再改。',
      '有志愿者在范围之外',
      { type: 'warning', confirmButtonText: '仍然修改，保留这些人',
        cancelButtonText: '先去名单页处理', customStyle: { whiteSpace: 'pre-line' } })
  } catch { tab.value = 'roster'; return }
  await saveBase(true)
}

// —— 发送通知 ——
function openNotify() {
  // 正筛着几个岗位时，发通知默认就发给他们
  notifyForm.value = { scope: 'all', position_ids: [...rosterPositions.value],
                       title: '', content: '', need_ack: false, files: [], links: [] }
  notifyDlg.value.visible = true
}

// 通知附件先传上去拿 id，发送时随通知带上；企业微信推送里只写一句去平台下载
const NOTIFY_FILE_LIMIT = 5
async function uploadNotifyFile({ file }) {
  notifyDlg.value.uploading = true
  try {
    const d = await uploadFile(`/api/staff/activities/${activityId}/notify-files`, file)
    notifyForm.value.files.push({ id: d.id, title: d.title })
  } catch { /* uploadFile 已经提示过 */ } finally {
    notifyDlg.value.uploading = false
  }
}

// 通知里的链接：规则同后端（只收 http/https，没写开头的补 https://），这里先拦一道
const NOTIFY_LINK_LIMIT = 5
function fixNotifyUrl(u) {
  u = (u || '').trim()
  return u && !/^[a-z][a-z0-9+.-]*:/i.test(u) ? `https://${u}` : u
}
function badNotifyUrl(u) {
  const v = fixNotifyUrl(u)
  return !!v && (!/^https?:\/\/\S+$/i.test(v) || v.length > 500)
}

async function sendNotify() {
  const f = notifyForm.value
  if (!f.title.trim()) return ElMessage.warning('请填写通知标题')
  if (!f.content.trim()) return ElMessage.warning('请填写通知内容')
  if (f.scope !== 'all' && !f.position_ids.length) {
    return ElMessage.warning('请选择岗位')
  }
  // 名称网址都空的行当没加；只填了名称的要补网址
  const links = f.links.filter(l => l.name.trim() || l.url.trim())
  for (const [i, l] of links.entries()) {
    if (!l.url.trim()) return ElMessage.warning(`请填写第 ${i + 1} 个链接的网址`)
    if (badNotifyUrl(l.url)) {
      return ElMessage.warning(`第 ${i + 1} 个链接的网址需以 http:// 或 https:// 开头`)
    }
  }
  notifyDlg.value.saving = true
  try {
    const d = await api.post(`/api/staff/activities/${activityId}/notify`, {
      scope: f.scope,
      position_ids: f.scope === 'all' ? [] : f.position_ids,
      title: f.title.trim(),
      content: f.content.trim(),
      need_ack: f.need_ack,
      file_ids: f.files.map(x => x.id),
      links: links.map(l => ({ name: l.name.trim(), url: fixNotifyUrl(l.url) })),
    })
    ElMessage.success(`已发送给 ${d.count} 人`
      + (f.need_ack ? '，可在「签收情况」查看进度' : ''))
    notifyDlg.value.visible = false
    loadBatches()
  } catch { /* toast by api */ } finally {
    notifyDlg.value.saving = false
  }
}

// —— 状态流转 ——
// —— 撤回发布 ——
const canUnpublish = computed(() => !isRecord.value
  && ['published', 'closed'].includes(act.value?.status))
const unpublishBusy = ref(false)
async function unpublishAct() {
  try {
    await ElMessageBox.confirm('撤回后活动将从活动广场下架，回到「待发布」状态，岗位和设置保持不变，'
      + '可随时重新发布。重新发布时不会再次发送上新提醒。确定撤回吗？', '撤回发布', { type: 'warning' })
  } catch { return }
  unpublishBusy.value = true
  try {
    await api.post(`/api/staff/activities/${activityId}/unpublish`)
  } catch { loadAll(); return } finally { unpublishBusy.value = false }
  ElMessage.success('已撤回发布')
  loadAll()
}

async function transition(action) {
  await api.post(`/api/staff/activities/${activityId}/${action}`)
  ElMessage.success('操作成功')
  loadAll()
}

// —— 导出 ——
// 排班表：活动概览、志愿者信息、一张排班总表（一人一个岗位一行，含签到状态），交付现场
function doExport() { dl(`/api/staff/activities/${activityId}/export.xlsx`) }
// 问卷结果：按岗位挑人；有附件时再问要不要一起下附件包
const answersDlg = ref({ visible: false, positions: [] })
function openAnswersExport() {
  // 正筛着几个岗位时，导出默认就是这几个
  answersDlg.value = { visible: true, positions: [...rosterPositions.value] }
}
function doAnswersExport() {
  const { positions: p } = answersDlg.value
  const q = new URLSearchParams()
  if (p.length) q.set('positions', p.join(','))
  answersDlg.value.visible = false
  downloadExport(`/api/staff/activities/${activityId}/answers`, q.toString())
}
// 时长记录：第一页给志愿北京录时长（姓名、学号、身份证号、时长、备注），
// 第二页「劳务」列有劳务的人（姓名、学号、学院、劳务时长、所在时段与岗位）
function doExportHours() { dl(`/api/staff/activities/${activityId}/hours.xlsx`) }

// —— 提交审批 ——
const approval = ref(null)
const depts = ref([])
// 志愿北京对接部门的实际名称（登录信息里带下来），文案里别写死部门名
const vbDept = computed(() => auth.user?.vb_dept_name || '校青协')
const submitDlg = ref({ visible: false, deptId: '', note: '', busy: false })

async function loadApproval() {
  approval.value = await api.get(
    `/api/staff/activities/${activityId}/approval`, { silent: true })
}

async function openSubmit() {
  // 先验结构再开窗：让人选完部门、写完备注才被告知「还没有岗位」，等于白填
  try {
    await api.get(`/api/staff/activities/${activityId}/submit-check`)
  } catch { return }        // 错误提示由 api 层统一弹出
  depts.value = await api.get('/api/staff/departments')
  await Promise.all([loadSubmitFiles(), loadDocTemplates()])
  // 青协的人建的活动已经按所在部门预填了归口，这里带出来，可以改
  submitDlg.value = { visible: true, deptId: act.value?.approval_dept_id || '',
                      note: '', publishMode: 'auto', publishAt: '', busy: false }
}

// 二级团体活动要立项书：选中归口开了「需交立项书/结项书」的部门时，在对话框里就地上传
const submitFiles = ref(null)
const submitExternal = computed(() =>
  !!depts.value.find(x => x.id === submitDlg.value.deptId)?.external)
async function loadSubmitFiles() {
  submitFiles.value = await api.get(`/api/staff/activities/${activityId}/project-files`)
}

// 立项书、结项书的空白模板（志愿北京对接部门的部长上传），在要传文件的地方给下载链接
const docTemplates = ref(null)   // vuecheck: script-only，模板只通过 templates 读它
const templates = computed(() => Object.fromEntries(
  (docTemplates.value?.items || []).map(x => [x.slot, x.file])))
async function loadDocTemplates() {
  docTemplates.value = await api.get('/api/staff/doc-templates', { silent: true })
    .catch(() => null)
}

async function doSubmit() {
  const d = submitDlg.value
  if (!d.deptId) return ElMessage.warning('请选择审批部门')
  if (submitExternal.value && !submitFiles.value?.proposal) {
    const dept = depts.value.find(x => x.id === d.deptId)?.name
    return ElMessage.warning(`提交「${dept}」审批须先上传立项书`)
  }
  const scheduled = !isRecord.value && d.publishMode === 'scheduled'
  if (scheduled && !d.publishAt) return ElMessage.warning('请选择发布时间')
  d.busy = true
  try {
    const r = await api.post(`/api/staff/activities/${activityId}/submit`,
                             { department_id: d.deptId, note: d.note,
                               publish_mode: d.publishMode,
                               publish_at: scheduled ? toISO(d.publishAt) : null })
    ElMessage.success(`已提交，等待 ${r.assignee} 审批`)
    d.visible = false
    loadAll()
  } finally { d.busy = false }
}

// —— 定时发布（审批通过、还没发布时）——
const scheduleDlg = ref({ visible: false, at: '', busy: false })
function openSchedule() {
  scheduleDlg.value = { visible: true, at: act.value.publish_at || '', busy: false }
}
async function setPublishMode(body) {
  scheduleDlg.value.busy = true
  try {
    await api.post(`/api/staff/activities/${activityId}/publish-mode`, body)
    return true
  } catch { return false } finally { scheduleDlg.value.busy = false }
}
async function saveSchedule() {
  const d = scheduleDlg.value
  if (!d.at) return ElMessage.warning('请选择发布时间')
  if (!await setPublishMode({ publish_mode: 'scheduled', publish_at: toISO(d.at) })) return
  d.visible = false
  await loadAll()
  ElMessage.success(`将于 ${fmtShortDT(act.value.publish_at)} 自动发布`)
}
async function cancelSchedule() {
  try {
    await ElMessageBox.confirm('取消后活动不会自动发布，需要手动点击「立即发布」。确定取消吗？',
      '取消定时', { type: 'warning', confirmButtonText: '取消定时', cancelButtonText: '保留' })
  } catch { return }
  if (await setPublishMode({ publish_mode: 'manual' })) await loadAll()
}

// —— 恢复招募 ——
const reopenDlg = ref({ visible: false, regEnd: '', busy: false })
const openReopen = () => { reopenDlg.value = { visible: true, regEnd: '', busy: false } }

/** 恢复招募后补位时，有的场次正被抢报、锁一时排不上，那几场的候补没补上 */
function warnBusy(names) {
  if (!names?.length) return
  ElMessage({ type: 'warning', duration: 8000, showClose: true,
              message: `${names.map(n => `「${n}」`).join('、')}此刻报名的人多，`
                + '空出的名额没来得及给候补，请稍后到名单里手动转正' })
}

async function doReopen() {
  const d = reopenDlg.value
  if (!d.regEnd) return ElMessage.warning('请选择新的报名截止时间')
  d.busy = true
  try {
    const r = await api.post(`/api/staff/activities/${activityId}/reopen`,
                             { reg_end: toISO(d.regEnd) })
    ElMessage.success('已恢复招募'
      + (r.promoted ? `；已通知 ${r.promoted} 位候补确认转正` : ''))
    warnBusy(r.busy)
    d.visible = false
    loadAll()
  } finally { d.busy = false }
}

// —— 时长申诉 ——
const appeals = ref([])
const pendingAppeals = computed(
  () => appeals.value.filter(a => a.status === 'pending').length)
const resolveDlg = ref({ visible: false, row: null, accept: true,
                         hours: 1, reply: '', busy: false })

async function loadAppeals() {
  appeals.value = await api.get(
    `/api/staff/activities/${activityId}/hours-appeals`)
}

function openResolve(row, accept) {
  resolveDlg.value = { visible: true, row, accept, hours: row.claimed_hours,
                       reply: '', busy: false }
}

async function doResolve() {
  const d = resolveDlg.value
  if (!d.reply.trim()) return ElMessage.warning('请填写理由')
  d.busy = true
  try {
    await api.post(`/api/staff/hours-appeals/${d.row.id}/resolve`,
      { accept: d.accept, hours: d.accept ? d.hours : null, reply: d.reply })
    ElMessage.success(d.accept ? '已采纳，时长已更新' : '已答复本人')
    d.visible = false
    loadAppeals()
    hoursPreview(true)
  } finally { d.busy = false }
}

/** 名单导入改了人或数：时长页的总账跟着变，已经打开过的话刷一下。 */
function onRecordChanged() {
  if (hoursState.value?.items) hoursPreview(true)
}

/** 刷新这一页：时长本身与申诉列表一起拉，两边都会随志愿者的动作变。 */
async function refreshHours() {
  await Promise.all([hoursPreview(true), loadAppeals()])
}

// 加载时长预览（含手动添加的记录）；silent=true 时不弹「暂无签到数据」提示
async function hoursPreview(silent = false) {
  hoursLoading.value = true
  try {
    const d = await api.get(`/api/staff/activities/${activityId}/hours`)
    // 时长只读（见模板里的说明），勾选确认时按后端算出来的值提交
    hours.value = d.items || []
    hoursState.value = d
    hoursAt.value = Date.now()
    hoursSel.value = []
    if (!hours.value.length && !silent) ElMessage.info('暂无签到数据')
  } finally { hoursLoading.value = false }
}

function onHoursSelect(rows) { hoursSel.value = rows }

/** 改时长的接口回来后的提示：核准过的活动改了数会被撤销核准，要说清楚。 */
function hoursChanged(d, text) {
  if (d.reapproval_required) {
    ElMessage.warning(`${text}；原时长核准已撤销，请重新核准`)
  } else {
    ElMessage.success(text)
  }
}

// 确认选中志愿者的时长
async function confirmSelectedHours() {
  if (!hoursSel.value.length) return ElMessage.warning('请先勾选志愿者')
  // 按后端算出来的数值确认：勾选的意义是
  // 「只确认这几个人」，比如把未签退的几条留着逐条核对
  const items = hoursSel.value.map(r => ({
    student_id: r.user.student_id, hours: Number(r.hours),
  }))
  try {
    const d = await api.post(`/api/staff/activities/${activityId}/hours/confirm`, { items })
    hoursChanged(d, `已确认 ${d.count} 名志愿者的时长`)
    hoursPreview(true)
  } catch { /* toast by api */ }
}

// 确认全部志愿者时长
async function confirmAllHours() {
  try {
    const d = await api.post(`/api/staff/activities/${activityId}/hours/confirm`, {})
    if (d.reapproval_required) ElMessage.warning(d.message)
    else ElMessage.success(d.message || `已确认 ${d.count} 名志愿者的时长`)
    hoursPreview(true)
  } catch { /* toast by api */ }
}

// 手动添加时长（不依赖签到，如签到漏扫、中途离场）。批量：一次给多人写同一条时长
async function addManualHours() {
  const { userIds, sign, hours, note, date } = mh.value
  if (!userIds.length) return ElMessage.warning('请先选择志愿者')
  if (!note.trim()) return ElMessage.warning('备注必填：写清楚为什么加、为什么扣')
  if (!date) return ElMessage.warning('请选择服务日期：这段时长算哪一天的服务')
  // 扣减就是同一个接口传负数——后台按正负分「加」和「扣」，台账上是一段
  const value = sign === 'deduct' ? -Math.abs(hours) : Math.abs(hours)
  if (payByPosition.value && sign === 'add' && !mh.value.unit && mh.value.pay_optional
      && !mh.value.pay_note.trim()) return ElMessage.warning('请填写劳务备注')
  try {
    const extra = payByPosition.value
      ? { unit: mh.value.unit,
          pay_optional: !mh.value.unit && sign === 'add' && mh.value.pay_optional,
          pay_note: mh.value.pay_note }
      : {}
    const d = await api.post(`/api/staff/activities/${activityId}/hours/manual`,
      { items: userIds.map(sid => ({ student_id: sid, hours: value, note })), date, ...extra })
    hoursChanged(d, `已为 ${d.count} 位志愿者${sign === 'deduct' ? '扣减' : '添加'}时长`)
    // 日期留着：一场活动的时长常是连着录几条，每来一条都重挑一次日历是白费事
    mh.value = { userIds: [], sign: 'add', hours: 0.5, note: '', date,
                 unit: '', pay_optional: false, pay_note: '' }
    hoursPreview(true)
  } catch { /* toast by api */ }
}

// —— 报酬方式 ——
const payByPosition = computed(() => act.value?.pay_mode === 'position')
const payModeLabel = computed(
  () => PAY_MODES.find(m => m.code === act.value?.pay_mode)?.label || '')
// 按岗位分别选择时开了可选劳务的岗位与培训彩排，「时长管理」页顶部列出来
const payNames = computed(() => [...new Set([
  ...posts.value.filter(x => x.p.pay_optional).map(x => x.p.name),
  ...assignShifts.value.flatMap(g => realPositions(g))
    .filter(p => p.pay_optional).map(p => p.name),
  ...(act.value?.trainings || []).filter(t => t.pay_optional).map(t => t.name),
])])
const payDlg = ref({ visible: false, busy: false, form: { pay_mode: 'hours', pay_note: '' } })
const guardPay = useCloseGuard(() => payDlg.value.form)
function openPayDlg() {
  payDlg.value = { visible: true, busy: false,
                   form: { pay_mode: act.value.pay_mode, pay_note: act.value.pay_note || '' } }
}
/** 改了报酬方式、撤销了核准：说清楚要重新核准。返回是否已经提示过。 */
function payChangedToast(d) {
  if (!d?.reapproval_required) return false
  ElMessage.warning('报酬方式已修改，原时长核准已撤销，请重新核准；有时长记录的志愿者需重新确认。')
  return true
}
async function savePayMode() {
  const f = payDlg.value.form
  if (f.pay_mode === 'whole' && !f.pay_note.trim()) return ElMessage.warning('请填写劳务备注')
  payDlg.value.busy = true
  try {
    const d = await api.patch(`/api/staff/activities/${activityId}`,
                              { pay_mode: f.pay_mode, pay_note: f.pay_note })
    if (!payChangedToast(d)) ElMessage.success('已保存')
    payDlg.value.visible = false
    await loadAll()
    hoursPreview(true)
  } finally { payDlg.value.busy = false }
}

// 手动加扣「计入岗位」的选项：选中的志愿者都参加过的那几项。有人还没进时长表
// （一次都没签到）就没有可选的，只能不计入
const mhUnits = computed(() => {
  const rows = mh.value.userIds.map(sid => hours.value.find(r => r.user.student_id === sid))
  if (!rows.length || rows.some(r => !r)) return []
  return rows[0].units.filter(u => rows.every(r => r.units.some(x => x.key === u.key)))
})
// 只选了一位志愿者、他只参加过一项：自动选上
watch(() => [mh.value.userIds.length, mhUnits.value.length], () => {
  if (mh.value.userIds.length === 1 && mhUnits.value.length === 1) {
    mh.value.unit = mhUnits.value[0].key
  } else if (!mhUnits.value.some(u => u.key === mh.value.unit)) {
    mh.value.unit = ''
  }
})

const anchorDlg = ref({ visible: false, busy: false, row: null, part: null, name: '',
                        units: [], unit: '', pay_optional: false, pay_note: '' })
function openAnchor(row, part) {
  if (!row.record_id) return ElMessage.warning('该行尚无时长记录，请先确认时长')
  anchorDlg.value = {
    visible: true, busy: false, row, part, name: row.user.name, units: row.units || [],
    unit: part.anchored && part.shift_id
      ? (row.units || []).find(u => u.key === `u:${part.shift_id}:${part.position_id || ''}`)?.key || ''
      : '',
    pay_optional: !!part.pay_optional, pay_note: part.pay_note || '',
  }
}
async function saveAnchor() {
  const d = anchorDlg.value
  if (!d.unit && d.pay_optional && !d.pay_note.trim()) return ElMessage.warning('请填写劳务备注')
  d.busy = true
  try {
    const r = await api.post(
      `/api/staff/activities/${activityId}/hours/segments/${d.row.record_id}/${d.part.id}/anchor`,
      { unit: d.unit, pay_optional: !d.unit && d.pay_optional, pay_note: d.pay_note })
    hoursChanged(r, '已指定')
    d.visible = false
    hoursPreview(true)
  } finally { d.busy = false }
}

/** 删掉手动加的那一段（不是整笔账）。按段编号删，不按它在明细里排第几：
 *  这张明细是现拼的，和库里那一笔的顺序不一定一样（见后端 hours_manual_delete）。 */
async function delManualPart(row, part) {
  if (!row.record_id) return ElMessage.warning('该行尚无时长记录，无法删除')
  const d = await api.del(
    `/api/staff/activities/${activityId}/hours/manual/${row.record_id}/${part.id}`)
  hoursChanged(d, '已删除该段时长')
  hoursPreview(true)
}

// 核准：定下这场活动的时长，通知每个人，并给一段申诉时间
async function openApprove() {
  if (!hours.value.length) {
    // 没有任何时长：没什么可通知、可申诉的，后台核准即锁定，活动直接完成
    try {
      await ElMessageBox.confirm('本活动没有时长记录，核准后直接完成。', '核准时长',
                                 { confirmButtonText: '核准', type: 'warning' })
    } catch { return }
    const r = await api.post(`/api/staff/activities/${activityId}/hours/approve`,
                             { appeal_deadline: '' })
    ElMessage.success(r.message)
    hoursPreview(true)
    loadAll()
    return
  }
  approveDlg.value = {
    visible: true, busy: false,
    deadline: new Date(hoursState.value.default_deadline.replace(' ', 'T')),
  }
}
// 提醒按钮为什么不能点；空串 = 能点。截止、30 分钟内点过由后端给原因
const remindBlock = computed(() => {
  const s = hoursState.value
  if (s.remind_block) return s.remind_block
  if (!s.unconfirmed) return '志愿者均已确认'
  return ''
})
async function doRemind() {
  const s = hoursState.value
  try {
    await ElMessageBox.confirm(
      `将提醒 ${s.unconfirmed} 位尚未确认时长的志愿者于 ${fmtShortDT(s.appeal_deadline)} 前确认。有申诉待处理的志愿者不发送提醒。`,
      '提醒未确认的人', { confirmButtonText: '发送提醒' })
  } catch { return }
  remindBusy.value = true
  try {
    const r = await api.post(`/api/staff/activities/${activityId}/hours/remind`)
    ElMessage.success(`已提醒 ${r.count} 人`)
  } finally {
    remindBusy.value = false
    hoursPreview(true)
  }
}
function openDeadline() {
  deadlineDlg.value = {
    visible: true, busy: false,
    deadline: new Date(hoursState.value.appeal_deadline.replace(' ', 'T')),
  }
}
async function doDeadline() {
  const d = deadlineDlg.value
  if (!d.deadline) return ElMessage.warning('请选择确认截止时间')
  d.busy = true
  try {
    const r = await api.post(`/api/staff/activities/${activityId}/hours/deadline`,
                             { appeal_deadline: toISO(d.deadline) })
    ElMessage.success(r.count ? `已修改，已通知 ${r.count} 人` : '已修改，无需通知')
    d.visible = false
    hoursPreview(true)
  } finally { d.busy = false }
}
async function doApprove() {
  const d = approveDlg.value
  if (!d.deadline) return ElMessage.warning('请选择申诉截止时间')
  d.busy = true
  try {
    const r = await api.post(`/api/staff/activities/${activityId}/hours/approve`,
                             { appeal_deadline: toISO(d.deadline) })
    ElMessage.success(r.message)
    d.visible = false
    hoursPreview(true)
    loadAll()
  } finally { d.busy = false }
}

// 时长要由校青协审核过才算数：提交给归口部长，通过之后才锁定。
// 志愿北京活动名称一并填（预先填上之前存过的），锁定后推给志愿北京对接部门核对
// 时长审核要附的两份盖章材料；template 是对应空白模板的格子名
const STAMPED_SLOTS = [{ kind: 'stamped', label: '盖章立项书（即盖章项目申请书）', template: 'proposal' },
                       { kind: 'closing', label: '盖章结项书（即盖章时长认证明细）', template: 'closing' }]
const lockFiles = ref(null)
async function loadLockFiles() {
  lockFiles.value = await api.get(`/api/staff/activities/${activityId}/project-files`)
}
// 对话框里传了文件，页面上「还缺哪几份」的提示也跟着刷新
function onLockFileChanged() {
  loadLockFiles()
  hoursPreview(true)
}

async function submitLockNow() {
  const s = hoursState.value
  await Promise.all([loadLockFiles(), loadDocTemplates()])
  lockDlg.value = {
    visible: true, busy: false, note: '',
    // 申诉期没过就提交，等于把还没表态的人的申诉机会一起交掉了：说清楚再让他点
    early: !!s.appeal_deadline && new Date(s.appeal_deadline) > new Date(),
    names: [...(s.vb_names || [])],
  }
}
async function doSubmitLock() {
  const d = lockDlg.value
  const missing = lockFiles.value?.external
    ? STAMPED_SLOTS.filter(s => !lockFiles.value[s.kind]).map(s => s.label) : []
  if (missing.length) return ElMessage.warning(`请先上传${missing.join('和')}`)
  if (!d.names.length) return ElMessage.warning('请填写志愿北京上的活动名称（至少一个）')
  d.busy = true
  try {
    await api.post(`/api/staff/activities/${activityId}/hours/lock-request`,
                   { vb_names: d.names, note: d.note.trim() })
    ElMessage.success('已提交，等校青协审核')
    d.visible = false
    hoursPreview(true)
    loadAll()
  } finally { d.busy = false }
}

// 锁定之后要改，报归口部长审批
async function openUnlock() {
  const { value } = await ElMessageBox.prompt(
    '写清要改什么、为什么改，归口部长看到的就是这句话。', '申请解锁时长',
    { inputType: 'textarea', inputPlaceholder: '如：漏算了两位同学的加班时长',
      inputValidator: v => (v || '').trim().length >= 5 || '至少 5 个字' })
  await api.post(`/api/staff/activities/${activityId}/hours/unlock-request`,
                 { reason: value.trim() })
  ElMessage.success('已提交，等部长审批')
  hoursPreview(true)
}

// 时长是不是被冻着：锁定后不能改，报了审核等结果的时候也不能改
const hoursFrozen = computed(
  () => !!hoursState.value.locked_at || !!hoursState.value.lock_pending)

/** 整个活动一张名单：一次取回全部服务场次的人，筛选在本地做。 */
async function refreshRoster() {
  roster.value = await api.get(`/api/staff/activities/${activityId}/roster`)
  rosterAt.value = Date.now()
}

// —— 名单的筛选 ——
/** 岗位选项：普通岗位各自一条（带自己的时段），每一批统一分配单列一组。
 *
 * 筛选、调岗、补招、发通知、导出问卷都从这一份里挑：管理者认岗位，
 * 场次那一层对他不露面——普通岗位一岗一场，岗位名就是场次名。
 */
const positionGroups = computed(() => {
  const posts = { key: 'post', label: '岗位（报名即选岗位）', items: [] }
  const byShift = new Map()
  for (const p of roster.value.positions || []) {
    if (!p.needs_assign) {
      posts.items.push({ ...p, label: `${p.name}（${p.time_text}）` })
      continue
    }
    if (!byShift.has(p.shift_id)) {
      byShift.set(p.shift_id, { key: p.shift_id, items: [],
                                label: `${p.shift_name}（${p.time_text}）` })
    }
    // 组标题已经写了这一批的名字和时段，岗位名不再重复
    byShift.get(p.shift_id).items.push({ ...p, label: p.name })
  }
  return [...(posts.items.length ? [posts] : []), ...byShift.values()]
})
/** 名单上出现过的日期。选了某一天，看到的就是那天有时段的岗位上的人。 */
const rosterDays = computed(() => [...new Set(
  (roster.value.positions || []).flatMap(p => p.days || []))].sort())
const rosterGroupName = { enrolled: '已报名名单', waitlist: '候补与待确认',
                          excused: '培训/彩排请假', cancelled: '退选记录（近 20 条）' }
function rosterRows(st) {
  const pick = new Set(rosterPositions.value)
  const q = rosterQuery.value.trim().toLowerCase()
  return (roster.value[st] || []).filter(
    // 培训/彩排请假那一组没有自己的岗位，按本人报的服务岗位（position_ids）筛
    r => (!pick.size || pick.has(r.position_id)
          || (r.position_ids || []).some(id => pick.has(id)))
      && (!rosterDay.value || (r.days || []).includes(rosterDay.value))
      && (!q || (r.user?.name || '').toLowerCase().includes(q)
          || (r.user?.student_id || '').includes(q)))
}
const rosterTitle = st => `${rosterGroupName[st]}（${rosterRows(st).length} 人）`
const rosterEmpty = st => (rosterPositions.value.length || rosterDay.value
  || rosterQuery.value.trim() ? '该筛选条件下暂无人员' : { enrolled: '暂无志愿者报名', waitlist: '暂无候补',
                              excused: '暂无请假', cancelled: '暂无退选' }[st])
/** 筛到的那一批统一分配：要求选中的岗位全都属于同一批统一分配——
 *  混着普通岗位时「排哪一场」没有答案。 */
const filterShift = computed(() => {  // vuecheck: script-only
  const picked = (roster.value.positions || []).filter(
    p => rosterPositions.value.includes(p.id))
  const ids = new Set(picked.map(p => p.shift_id))
  if (ids.size !== 1 || picked.some(p => !p.needs_assign)) return null
  return shifts.value.find(g => g.id === picked[0].shift_id) || null
})
// 看全部岗位（没按岗位筛）时，在选批弹窗里挑中的那一批；只有一批时就是它
const assignPickId = ref('')  // vuecheck: script-only
const pickedShift = computed(() => (  // vuecheck: script-only
  rosterPositions.value.length ? null
  : assignShifts.value.find(g => g.id === assignPickId.value) || null))
/** 一键分配、导入排班、分配方案作用于哪一批统一分配。 */
const assignShift = computed(() => filterShift.value || pickedShift.value)
/** 名单标题行要不要放一键分配、导入排班：筛到了一批，或看全部岗位且活动有统一分配。 */
const assignEntry = computed(() => !!filterShift.value
  || (!rosterPositions.value.length && assignShifts.value.length > 0))
const assignPickDlg = ref({ visible: false, mode: 'preview' })
// 拖到「导入排班」上的那份表：先选好批次再交给分配方案，不再弹选文件框
let importFile = null
function dropImport(files) { startAssign('import', files[0]) }
/** 点一键分配 / 导入排班：批次已定就直接做；看全部岗位且不止一批时先问是哪一批。 */
function startAssign(mode, file = null) {
  importFile = file
  if (filterShift.value) return runAssign(mode)
  if (assignShifts.value.length === 1) return pickAssign(assignShifts.value[0], mode)
  assignPickDlg.value = { visible: true, mode }
}
async function pickAssign(g, mode) {
  assignPickDlg.value.visible = false
  assignPickId.value = g.id
  await nextTick()   // 等分配方案按这一批挂上
  runAssign(mode)
}
function runAssign(mode) {
  if (mode === 'import' && importFile) assignPanel.value.importFile(importFile)
  else if (mode === 'import') assignPanel.value.openImport()
  else assignPanel.value.runPreview()
}
/** 候补此刻为什么不自动顶上：只说筛选到的那几个岗位。 */
const promoteStops = computed(() => {
  const shown = new Set(rosterRows('waitlist').map(r => r.shift_id))
  return (roster.value.shifts || []).filter(
    g => g.auto_promote_stop && (!shown.size || shown.has(g.id)))
})

// 只有「岗位设了组长」的人才能被指定；没岗位的人后端也会拒
function canBeLeader(row) {
  const p = roster.value?.positions?.find(x => x.id === row.position_id)
  return row.status === 'enrolled' && !!p?.needs_leader
}

const assignPanel = ref(null)
const archiveDrawer = ref(null)
const violationDlg = ref(null)
// 只看得到报了本活动的人的档案；接口会按活动校验
function openArchive(u) {
  archiveDrawer.value.open(`/api/staff/activities/${activityId}/volunteers/${u.id}/archive`)
}

async function setLeader(row, on) {
  const d = await api.post(`/api/staff/enrollments/${row.enrollment_id}/leader`,
                           { is_leader: on })
  ElMessage.success(on ? `已指定 ${row.user.name} 为组长`
                       : `已取消 ${row.user.name} 的组长身份`)
  loadAll()
  return d
}

// 自动递补停了之后手动补人；名额不够时后端会拦，提示去调岗位名额
async function promoteManually(w) {
  const d = await api.post(`/api/staff/enrollments/${w.enrollment_id}/promote`)
  ElMessage.success(`已通知 ${w.user.name} 确认，${fmtDT(d.confirm_deadline)} 前有效`)
  loadAll()
}

// —— 调岗 ——
function openMove(row) {
  moveDlg.value = { visible: true, saving: false, row }
  moveForm.value = { position: '', force: false }
}
/** 能调去哪儿：除了他现在这个岗位，本活动的岗位都能选（带余额）。 */
const moveTargets = computed(() => positionGroups.value.map(grp => ({
  ...grp,
  items: grp.items
    .filter(p => p.id !== moveDlg.value.row?.position_id)
    .map(p => ({ ...p, label: `${p.label}（余${Math.max(0, p.quota - p.enrolled)}）` })),
})).filter(grp => grp.items.length))

async function doMove() {
  const row = moveDlg.value.row
  const { position, force } = moveForm.value
  if (!position) return ElMessage.warning('请选择要调去的岗位')
  moveDlg.value.saving = true
  try {
    // 时段冲突先弹窗确认，确认了带 confirm_conflict 重发；名额、条件要勾强制
    const d = await withConflictConfirm(confirm => api.post(
      `/api/staff/enrollments/${row.enrollment_id}/move`,
      { position_id: position, force, confirm_conflict: confirm }),
    { head: `${row.user.name} 调岗后与以下安排时间冲突：`, ask: '仍要调岗？',
      activityId })
    if (!d) return
    ElMessage.success(d.summary || '已调岗')
    moveDlg.value.visible = false
    loadAll()
  } catch (e) {
    // 名额、条件这类提示要显式勾强制：替他把勾打上，看过提示再点一次
    if ((e.message || '').includes('强制')) moveForm.value.force = true
  } finally {
    moveDlg.value.saving = false
  }
}

// —— 补招 ——
function openWalkin() {
  // 正筛着某一个岗位时，补招默认就补到那儿
  const only = rosterPositions.value.length === 1 ? rosterPositions.value[0] : ''
  walkinDlg.value = { visible: true, saving: false, step: 'form', items: [], counts: {} }
  walkinForm.value = { sid: '', position: only, force: false, confirm: false,
                       allowReassign: true, attached: [], party: false }
}
const walkinPosition = computed(  // vuecheck: script-only，模板经 walkinAttached 读它
  () => (roster.value.positions || []).find(p => p.id === walkinForm.value.position))
// 对所选岗位生效、还没结束的培训/彩排，口径同后端 enroll_logic.attached_shifts
// 与 bindable：已经结束的不连带报上，不给勾
const walkinAttached = computed(
  () => (walkinPosition.value ? attachedOf(walkinPosition.value) : [])
    .filter(t => !t.end_time || parseTime(t.end_time) > serverNow()))
// 逐个结果的四种状态，口径同后端 add_walkins
const WALKIN_STATUS = {
  added: { label: '可加入', type: 'success' },
  clash: { label: '时段冲突，待确认', type: 'warning' },
  full: { label: '名额已满，待强制', type: 'warning' },
  error: { label: '不能加入', type: 'danger' },
}
const walkinSummary = computed(() => {
  const c = walkinDlg.value.counts
  const rest = [c.clash && `时段冲突 ${c.clash} 人`, c.full && `名额已满 ${c.full} 人`,
    c.error && `不能加入 ${c.error} 人`].filter(Boolean).join('，')
  const head = walkinDlg.value.step === 'done' ? `已加入 ${c.added} 人` : `可加入 ${c.added} 人`
  return rest ? `${head}；${rest}` : head
})

function walkinRequest(preview) {
  const f = walkinForm.value
  const p = walkinPosition.value
  // 岗位自带场次，所以补招就报到这个岗位所属的那一场上去
  return api.post(`/api/staff/shifts/${p.shift_id}/add-walkins`, {
    student_ids: [f.sid],
    // 选了「待分配」就是先不定岗位，排班时再定
    position_id: p.is_placeholder ? '' : p.id,
    allow_reassign: f.allowReassign,
    attached_ids: f.attached.filter(id => walkinAttached.value.some(a => a.id === id)),
    force: f.force, party_school: f.party, confirm_conflict: f.confirm, preview })
}

async function previewWalkin() {
  if (!walkinForm.value.sid.trim()) return ElMessage.warning('请填写学号')
  if (!walkinPosition.value) return ElMessage.warning('请选择岗位')
  walkinDlg.value.saving = true
  try {
    const d = await walkinRequest(true)
    Object.assign(walkinDlg.value, { step: 'preview', items: d.items, counts: d.counts })
  } catch { /* 整批的错（岗位不对、活动未发布等）api 已经弹过提示 */
  } finally {
    walkinDlg.value.saving = false
  }
}

async function addWalkin() {
  walkinDlg.value.saving = true
  try {
    const d = await walkinRequest(false)
    loadAll()
    // 预览之后名单可能又变了：全部加上就收起，否则把这次真加的结果摆出来
    if (d.counts.added === d.items.length) {
      ElMessage.success(`已补招 ${d.counts.added} 人`)
      walkinDlg.value.visible = false
      return
    }
    Object.assign(walkinDlg.value, { step: 'done', items: d.items, counts: d.counts })
    guardWalkin.snap()   // 已经加完了，关掉结果页不必再问「放弃修改」
  } catch { /* api 已经弹过提示 */
  } finally {
    walkinDlg.value.saving = false
  }
}

const dutyOptions = ref({})

async function loadManagers() {
  const d = await api.get(`/api/staff/activities/${activityId}/managers`)
  managers.value = d.items
  dutyOptions.value = d.duties
  await loadMgrCandidates('')
}

// 分工只影响通知发给谁，改了立刻生效，不用另点保存
async function saveDuties(row, duties) {
  row.duties = duties
  await api.patch(
    `/api/staff/activities/${activityId}/managers/${row.id}/duties`, { duties })
  ElMessage.success(duties.length ? '已更新通知分工' : '已改为接收全部通知')
}

/** 候选池：q 为空列原来的分层候选，非空则按姓名/学号模糊搜（结果里带学号）。
 *  搜索范围与候选池一样，只含有活动发起方/青协身份的人。 */
async function loadMgrCandidates(q) {
  const suffix = q ? `?q=${encodeURIComponent(q)}` : ''
  mgrCandidates.value = (await api.get(
    `/api/staff/activities/${activityId}/manager-candidates${suffix}`,
    { silent: true })).groups
}
// 输入里全是数字 = 当学号用（照着敲一个学号直接加）；否则当姓名去搜
const mgrIsSid = computed(() => /^\d+$/.test(mgrQuery.value))
// 下拉里没候选时说什么：输的是学号就说明「照学号加」，别写成「没匹配的人」
const mgrNoData = computed(() => {
  if (!mgrQuery.value) return '暂无候选人'
  return mgrIsSid.value
    ? '按学号添加' : '没有匹配的人（只查有活动发起方/青协身份的人）'
})
function searchManagerCandidates(q) {
  mgrQuery.value = (q || '').trim()
  if (!mgrQuery.value) return loadMgrCandidates('')
  // 全是数字时当学号用：不必去搜，添加时按学号加
  if (mgrIsSid.value) {
    mgrCandidates.value = []
    return
  }
  mgrSearching.value = true
  loadMgrCandidates(mgrQuery.value).finally(() => { mgrSearching.value = false })
}
function onMgrVisible(v) {
  if (v) return
  // 输入的是学号：面板收起时把它留在框里，接着点「添加管理者」就能加。
  // 远程搜索的框不会自己把输入值交给 v-model，得在这里收一下
  if (/^\d+$/.test(mgrQuery.value)) newMgrSid.value = mgrQuery.value
  // 搜索词清掉，回到原来的分层候选
  mgrQuery.value = ''
  loadMgrCandidates('')
}
// 选中一个候选人后也把搜索状态复位，下次打开是原来的分层候选
function onMgrPicked() {
  mgrQuery.value = ''
  loadMgrCandidates('')
}

async function addManager() {
  const sid = newMgrSid.value.trim()
  if (!sid) {
    return ElMessage.warning(mgrQuery.value
      ? '请从下拉候选里选择要添加的人' : '请输入学工号或选择候选人')
  }
  // 非数字不是学号：可能是没选中就点添加的姓名，别拿它当学号去查
  if (!/^\d+$/.test(sid)) {
    return ElMessage.warning(mgrQuery.value
      ? '候选里没有这个人，或姓名对不上；请从下拉里直接选一个人'
      : '请输入学工号，或输入姓名后从候选里选择')
  }
  try {
    await api.post(`/api/staff/activities/${activityId}/managers`,
                   { student_id: sid })
    ElMessage.success('已添加')
    newMgrSid.value = ''
    mgrQuery.value = ''
    await loadManagers()
  } catch { /* toast by api */ }
}
async function removeManager(row) {
  try {
    await api.del(`/api/staff/activities/${activityId}/managers/${row.id}`)
    ElMessage.success('已移除')
    await loadManagers()
  } catch { /* toast by api */ }
}
// 切到「时长管理」页签时自动加载时长预览（静默加载，不弹提示）。
// ?tab=hours 直达时 tab 一开始就是它，这个 watch 不会触发——那一路由
// loadAll 负责补上。
// 每次切回概览都重拉：在名单、签到、时长页里办完事，回来看到的是新数。
// 第一次进入时组件自己在挂载时拉
const overviewCard = ref(null)
watch(tab, async t => {
  if (t === 'overview') overviewCard.value?.load()
  if (t === 'hours') await refreshHours()
  if (t === 'acks') await loadBatches()
  if (t === 'logs') {
    // 变更记录是给「翻旧账」用的，多数人从不点开；进活动就拉 50 条，
    // 等于替没打开的页签白干一趟
    loadLogs()
  }
})
function toISO(v) {
  if (!v) return null
  const d = v instanceof Date ? v : new Date(v)
  const p = n => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}
</script>

<style scoped>
/* 「时长管理」页顶部的报酬方式那一行：行内的「修改」是小号链接，不放进 toolbar */
.pay-line { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.publish-row { margin-top: 8px; }
/* 新建按钮在下拉里：下拉本身是行内的，撑满一行才和没配 AI 时那个按钮一样宽 */
.new-post { display: flex; width: 100%; margin-top: 12px; }
.walkin-sum { margin: 0 0 8px; }
.walkin-opts { display: flex; flex-direction: column; gap: 4px; margin-top: 8px; }
.conflict-note { margin: 0 0 12px; line-height: 1.6; }
.conflict-add { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }
.conflict-pick { flex: 1; min-width: 160px; }
.conflict-row { display: flex; align-items: center; gap: 8px; padding: 8px 0;
  border-bottom: 1px solid var(--el-border-color-lighter); flex-wrap: wrap; }
.conflict-names { flex: 1; min-width: 0; }
.material-jump { display: flex; align-items: center; gap: 8px; }
.material-jump .muted, .muted { color: var(--el-text-color-secondary); font-size: 12px; }
.notify-file { display: flex; align-items: center; gap: 8px; line-height: 24px; }
.notify-link { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.notify-link .nl-name { width: 136px; flex: none; }
.notify-link .nl-url { flex: 1; min-width: 0; }
.notify-link .is-bad :deep(.el-input__wrapper) { box-shadow: 0 0 0 1px var(--el-color-danger) inset; }
.notify-link-err { color: var(--el-color-danger); font-size: 12px; line-height: 1.5; margin: -4px 0 8px; }
@media (max-width: 600px) {
  .notify-link { flex-wrap: wrap; }
  .notify-link .nl-name { width: 100%; }
}
/* 手机版时长卡片里的一行：标签 + 控件 */
.mh-row { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
/* 培训与彩排：一场一行 */
.att-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
           padding: 8px 0; border-bottom: 1px dashed #eceef1; }
.att-quick { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
/* 名单标题行：左边标题，右边一排动作；窄屏各占一行 */
.roster-head { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.roster-actions { display: inline-flex; gap: 8px; align-items: center; flex-wrap: wrap; }
/* 选批弹窗：一批一行，名称、时段、待分配人数 */
.assign-pick { display: flex; flex-direction: column; gap: 8px; }
.assign-pick-item { width: 100%; height: auto; padding: 10px 12px; margin-left: 0 !important; }
.assign-pick-item :deep(> span) { width: 100%; display: flex; align-items: center; gap: 8px;
                                  flex-wrap: wrap; }
.assign-pick-name { font-weight: 600; }
/* 两个条件选择框并排占满一行；窄屏自动叠成两行 */
.more-head { display: flex; align-items: center; gap: 8px; margin: 0 0 16px;
  padding: 8px 12px; border-radius: 4px; background: var(--el-fill-color-light);
  cursor: pointer; font-size: 13px; }
.more-title { flex: 1; min-width: 0; color: var(--el-text-color-regular); }
.more-toggle { flex-shrink: 0; color: var(--el-color-primary); }
.two-col { display: flex; gap: 8px; width: 100%; flex-wrap: wrap; }
.two-col > * { flex: 1 1 180px; min-width: 0; }
/* 招募弹窗：宽屏文案与二维码并排，窄屏竖排 */
.recruit { display: flex; gap: 16px; align-items: flex-start; }
.recruit-text { flex: 1; min-width: 0; }
.recruit-qr { width: 210px; flex-shrink: 0; text-align: center; }
.recruit-qr img { border: 1px solid #eceef1; border-radius: 8px; }
@media (max-width: 860px) {
  .recruit { flex-direction: column; }
  .recruit-qr { width: 100%; }
}

/* 页头两行：第一行活动名与状态，第二行时间与地点。挤在一行里时，长活动名会把
   状态、时间地点一起往右推，整块跟着溢出去 */
.hd-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
/* 禁用按钮外套的那层 span：跟着页头按钮排成一行，间距由那一行统一给 */
.unpublish-wrap { display: inline-flex; }
.hd-meta { margin-top: 4px; }

.sub-name { padding-left:24px; }
.tag-row { display:flex; flex-wrap:wrap; gap:4px; margin-top:4px; }
:deep(.sub-row) td { background:#fcfcfd; }
.group-card { border:1px solid #eceef1; border-radius:4px; padding:12px 14px; margin-bottom:12px; background:#fff; }
.g-head { display:flex; gap:12px; align-items:center; margin-bottom:8px; font-size:13.5px; flex-wrap:wrap;}
.side-stack { display: flex; flex-direction: column; gap: 12px; }
.side-stack .section-title { margin-top: 0; }
.wl-card { border-radius:4px; }
.wl-row { display:flex; gap:8px; align-items:center; padding:4px 0; font-size:13px; flex-wrap:wrap; }
.wl-item + .wl-item { border-top: 1px solid var(--el-border-color-lighter); }
.wl-item { padding: 4px 0; }
.wl-sub { padding-top: 0; font-size: 12px; }
.wl-ops { margin-left: auto; display: inline-flex; gap: 8px; align-items: center; }
button.dashed { border-style:dashed; }
.contacts-box { width: 100%; }
.contact-row { display: flex; gap: 8px; margin-bottom: 8px; align-items: center; }
.qr-preview { margin-top: 8px; display: flex; flex-direction: column; gap: 4px; align-items: flex-start; }
.qr-preview img { max-width: 160px; max-height: 160px; border-radius: 8px; border: 1px solid #e4e7ed; }
</style>
