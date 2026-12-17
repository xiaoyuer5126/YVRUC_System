<!-- 手机上的签到悬浮球：贴在屏幕右侧中间，只在此刻能签到或签退时出现。

     为什么要它：定位签到的入口在「我的报名」那一行里，人在现场着急时要先找到
     那一页、再找到那一行。球在志愿者端每一页都在，点一下就签。

     · 能签什么只听后端（signNow，见 composables/signNow.js），不自己算；
     · 刚签到的十分钟里签不了退，球不出现，到点自动以「签退」回来；
     · 有弹窗、抽屉开着时隐藏：球压在弹窗的按钮上会被误点；
     · 左边那一条（30px）是收起，收起后只留一个小把手；点其余地方都是签。
     电脑上不放（MainLayout 只在窄屏挂它）。 -->
<template>
  <template v-if="showBall">
    <button v-if="collapsed" type="button" class="ball-tab" :class="tone"
            :aria-label="t('展开签到入口')" @click="collapsed = false">
      <svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.5" aria-hidden="true">
        <path d="M15 6l-6 6 6 6" />
      </svg>
    </button>
    <div v-else class="checkin-ball" :class="tone">
      <button type="button" class="fold" :aria-label="t('收起')" :title="t('收起')"
              @click="collapsed = true">›</button>
      <button type="button" class="main" @click="onBall">
        <span class="ico" aria-hidden="true">
          <svg v-if="ready.length > 1" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2">
            <path d="M8 6h12M8 12h12M8 18h12" />
            <circle cx="4" cy="6" r="1" fill="#fff" /><circle cx="4" cy="12" r="1" fill="#fff" />
            <circle cx="4" cy="18" r="1" fill="#fff" />
          </svg>
          <svg v-else-if="ready[0].method === 'scan'" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2">
            <path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3M4 12h16" />
          </svg>
          <svg v-else viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2">
            <path d="M12 21s-7-6.2-7-11.5A7 7 0 0 1 19 9.5C19 14.8 12 21 12 21z" />
            <circle cx="12" cy="9.5" r="2.5" fill="#fff" />
          </svg>
        </span>
        <span class="txt">
          <span class="l1">{{ lines[0] }}</span>
          <span v-if="lines[1]" class="l2">{{ lines[1] }}</span>
        </span>
      </button>
    </div>
  </template>

  <!-- 同时能签几个：先选是哪一个 -->
  <el-drawer v-model="choosing" direction="btt" size="auto" :title="t('选择要签的岗位')"
             class="ball-chooser" append-to-body>
    <button v-for="x in ready" :key="x.enrollment_id + x.action" type="button" class="choice"
            @click="pick(x)">
      <span class="dot" :class="{ out: x.action === 'checkout' }">{{ dotText(x) }}</span>
      <span class="choice-txt">
        <b>{{ verb(x) }} · {{ x.name }}</b>
        <span class="dim">{{ subText(x) }}</span>
      </span>
    </button>
    <el-button class="choice-cancel" @click="choosing = false">{{ t('取消') }}</el-button>
  </el-drawer>

  <ScanCheckinDialog v-model="scanVisible" :action="scanLabel" @done="refreshSignNow" />
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import ScanCheckinDialog from './ScanCheckinDialog.vue'
import { t } from '../i18n'
import { geoSign, hhmm, leftText, readyItems, refreshSignNow, signButtonText } from '../composables/signNow'

const collapsed = ref(false)
const choosing = ref(false)
const scanVisible = ref(false)
const scanLabel = ref('签到')
const overlayOpen = ref(false)   // vuecheck: script-only
const tick = ref(0)          // vuecheck: script-only

const ready = computed(() => readyItems())
const showBall = computed(() => ready.value.length > 0 && !overlayOpen.value)

// 换了一批能签的（比如签退的时候到了），收起的球重新展开：收起是对上一件事说的
watch(() => ready.value.map(x => x.enrollment_id + x.action).join(','), (now, before) => {
  if (now !== before) collapsed.value = false
})

const tone = computed(() => {
  const r = ready.value
  return r.length === 1 && r[0].action === 'checkout' ? 'out' : ''
})

const verb = x => t(x.action === 'checkout' ? '签退' : '签到')
const dotText = x => (x.method === 'scan' ? t('扫') : t(x.action === 'checkout' ? '退' : '到'))
function subText(x) {
  const parts = [x.activity_title, x.time]
  if (x.action === 'checkout') parts.push(t('{0} 前签退', [hhmm(x.deadline)]))
  return parts.join(' · ')
}

const lines = computed(() => {
  void tick.value
  const r = ready.value
  if (r.length > 1) return [t('签到签退 · {0} 项', [r.length]), t('点开选择')]
  const x = r[0]
  if (x.method === 'scan') return [`${signButtonText(x)} · ${x.name}`, '']
  if (x.action === 'checkin') return [`${t('签到')} · ${x.name}`, t('点一下定位签到')]
  const left = leftText(x.deadline)
  const by = t('{0} 前签退', [hhmm(x.deadline)])
  return [`${t('签退')} · ${x.name}`, left ? `${by} · ${left}` : by]
})

function onBall() {
  if (ready.value.length > 1) choosing.value = true
  else go(ready.value[0])
}

function pick(x) {
  choosing.value = false
  go(x)
}

function go(x) {
  if (!x) return
  if (x.method === 'scan') {
    scanLabel.value = x.action === 'checkout' ? '签退' : '签到'
    scanVisible.value = true
    return
  }
  geoSign(x.enrollment_id, x.action)
}

/* 弹窗、抽屉、确认框开着时不出现。Element Plus 的这几样都套在 .el-overlay
   里，开着时它在页面上有尺寸；关上是 display:none 或者整个移除。 */
let observer = null
let raf = 0
function checkOverlay() {
  raf = 0
  overlayOpen.value = [...document.querySelectorAll('.el-overlay')]
    .some(el => el.getClientRects().length > 0)
}
let clock = 0
onMounted(() => {
  observer = new MutationObserver(() => {
    if (!raf) raf = requestAnimationFrame(checkOverlay)
  })
  observer.observe(document.body, { subtree: true, childList: true,
                                    attributes: true, attributeFilter: ['style', 'class'] })
  checkOverlay()
  // 「还剩几分钟」按本机时钟走字，不去问服务器
  clock = setInterval(() => { tick.value++ }, 30000)
})
onUnmounted(() => {
  observer?.disconnect()
  cancelAnimationFrame(raf)
  clearInterval(clock)
})
</script>

<style scoped>
.checkin-ball, .ball-tab {
  position: fixed; right: 0; top: 50%; transform: translateY(-50%); z-index: 1500;
  background: var(--el-color-primary); color: #fff;
  box-shadow: 0 4px 14px rgba(174, 11, 42, .35);
}
.checkin-ball.out, .ball-tab.out {
  background: var(--el-color-warning); box-shadow: 0 4px 14px rgba(201, 134, 31, .4);
}
.checkin-ball {
  display: flex; align-items: stretch; max-width: 260px;
  border-radius: 26px 0 0 26px; overflow: hidden;
}
.checkin-ball button {
  border: none; background: transparent; color: inherit; font-family: inherit;
  cursor: pointer; padding: 0;
}
.fold {
  flex: none; width: 30px; font-size: 20px; line-height: 1;
  border-right: 1px solid rgba(255, 255, 255, .35) !important;
}
.fold:active { background: rgba(0, 0, 0, .12) !important; }
.main {
  display: flex; align-items: center; gap: 8px; min-width: 0;
  padding: 8px 12px 8px 8px !important; text-align: left;
}
.ico {
  flex: none; width: 36px; height: 36px; border-radius: 50%;
  background: rgba(255, 255, 255, .22);
  display: flex; align-items: center; justify-content: center;
}
.ico svg { width: 20px; height: 20px; }
.txt { min-width: 0; line-height: 1.3; display: flex; flex-direction: column; }
.l1 { font-size: 14px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.l2 { font-size: 11px; opacity: .92; white-space: nowrap; }
.ball-tab {
  width: 26px; height: 56px; border: none; border-radius: 14px 0 0 14px; padding: 0;
  display: flex; align-items: center; justify-content: center; cursor: pointer;
}
.ball-tab svg { width: 16px; height: 16px; }
.ball-tab::after {
  content: ""; position: absolute; inset: 0; border-radius: inherit;
  box-shadow: 0 0 0 0 rgba(174, 11, 42, .5); animation: ball-pulse 1.8s infinite;
}
@keyframes ball-pulse { to { box-shadow: 0 0 0 10px rgba(174, 11, 42, 0); } }
@media (prefers-reduced-motion: reduce) { .ball-tab::after { animation: none; } }

.choice {
  display: flex; align-items: center; gap: 12px; width: 100%; text-align: left;
  border: 1px solid #eceef1; background: #fff; border-radius: 8px;
  padding: 12px; margin-bottom: 8px; font-family: inherit; cursor: pointer;
}
.dot {
  flex: none; width: 34px; height: 34px; border-radius: 50%;
  background: var(--el-color-primary); color: #fff;
  display: flex; align-items: center; justify-content: center; font-size: 13px; font-weight: 600;
}
.dot.out { background: var(--el-color-warning); }
.choice-txt { min-width: 0; display: flex; flex-direction: column; }
.choice-txt b { font-size: 15px; }
.choice-cancel { width: 100%; }
</style>
