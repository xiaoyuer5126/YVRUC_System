/** 志愿者此刻能签什么：手机悬浮球、首页「今天要参加的」卡片、「我的报名」共用。
 *
 *  能不能签只听后端的（/api/me/checkin-now，判定和签到接口是同一份
 *  checkin.self_sign），前端不另算：另算一套迟早会出现「球亮着、点了被挡回来」。
 *
 *  不轮询。重取只在这几个时候：打开页面、切回前台、签完一次，以及接口给出的
 *  下一个时刻到了（刚签到的人几点能签退、码几点截止、几点开始签到）——在那个
 *  时刻定一个闹钟，到点取一次。
 */
import { reactive } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { t, tCheckin } from '../i18n'

export const signNow = reactive({
  items: [],        // 此刻的几行：action 是 checkin / checkout / wait
  today: [],        // 今天有班的报名
  loaded: false,
  skew: 0,          // 服务器时间 − 本机时间（毫秒）：手机时间不准时「还剩几分钟」照样对
  busy: false,      // 正在取定位、提交：连点两下只算一次
  fail: null,       // 签到失败弹窗：{ title, text, retry }
})

export const parseTime = s => (s ? new Date(String(s).replace(' ', 'T')).getTime() : NaN)
export const serverNow = () => Date.now() + signNow.skew
export const hhmm = s => (s ? String(s).replace('T', ' ').slice(11, 16) : '')

/** 现在就能点的那几行（刚签到、还在等签退的不算） */
export const readyItems = () => signNow.items.filter(x => x.action === 'checkin' || x.action === 'checkout')

let alarm = 0
let inflight = null
let listening = false

function nextMoment() {
  const now = serverNow()
  const times = []
  for (const x of signNow.items) times.push(parseTime(x.checkout_from), parseTime(x.deadline))
  for (const x of signNow.today) times.push(parseTime(x.sign_from), parseTime(x.checkout_from))
  const future = times.filter(v => v > now)
  return future.length ? Math.min(...future) : 0
}

function arm() {
  clearTimeout(alarm)
  const at = nextMoment()
  if (!at) return
  // 浏览器的定时器最长约 24.8 天，超出会立刻触发；今天的事用不着那么久
  const wait = Math.min(at - serverNow() + 1500, 6 * 3600 * 1000)
  alarm = setTimeout(() => refreshSignNow(), wait)
}

/** 重取一次。同时有几处要取时只发一个请求。 */
export function refreshSignNow() {
  if (inflight) return inflight
  inflight = api.get('/api/me/checkin-now', { skipErrorToast: true })
    .then(d => {
      signNow.items = d.items || []
      signNow.today = d.today || []
      signNow.skew = parseTime(d.server_time) - Date.now() || 0
      signNow.loaded = true
      arm()
    })
    .catch(() => { /* 取不到就当没有可签的，页面上的签到入口照旧在「我的报名」 */ })
    .finally(() => { inflight = null })
  return inflight
}

function onVisible() {
  if (document.visibilityState === 'visible') refreshSignNow()
}

/** 挂上「切回前台就重取」。整个页面只挂一次。 */
export function watchSignNow() {
  if (!listening) {
    document.addEventListener('visibilitychange', onVisible)
    listening = true
  }
  refreshSignNow()
}

export function unwatchSignNow() {
  document.removeEventListener('visibilitychange', onVisible)
  listening = false
  clearTimeout(alarm)
  // 切到管理身份、退出登录：上一个视角的数据不能留着让首页卡片接着显示
  signNow.items = []
  signNow.today = []
  signNow.loaded = false
}

/** 按钮上的字：定位签到 / 定位签退 / 扫码签到 / 扫码签退 */
export function signButtonText(x) {
  const out = x.action === 'checkout'
  if (x.method === 'scan') return t(out ? '扫码签退' : '扫码签到')
  return t(out ? '定位签退' : '定位签到')
}

/** 失败的原因就在 PositionError.code 里，照它说；其余是服务端的原话。 */
function geoFailText(e, out) {
  if (typeof e?.code === 'number') {
    if (!window.isSecureContext) return t('定位只能在 https 下使用，请用平台正式网址打开')
    if (e.code === 1) return t(out ? '您未授权定位，无法签退；请在设置中允许后重试' : '您未授权定位，无法签到；请在设置中允许后重试')
    if (e.code === 2) return t('无法获取定位，请到空旷处或窗边重试')
    if (e.code === 3) return t('定位超时，请重试')
  }
  return e?.message || t(out ? '签退失败' : '签到失败')
}

/** 定位签到/签退：取一次坐标交给服务端比对，成功弹一句，失败弹窗说明原因。
 *
 *  失败用要点「知道了」才关的弹窗：一闪而过的提示在现场没人看得清，人只会
 *  反复点。弹窗里「重试」再走一遍。返回服务端的结果，失败返回 null。 */
export async function geoSign(enrollmentId, action = 'checkin') {
  if (signNow.busy) return null
  const out = action === 'checkout'
  const fail = text => {
    signNow.fail = {
      title: t(out ? '签退没有成功' : '签到没有成功'), text,
      retry: () => geoSign(enrollmentId, action),
    }
  }
  if (!navigator.geolocation) {
    fail(t('当前浏览器不支持定位'))
    return null
  }
  signNow.busy = true
  const tip = ElMessage({ message: t('正在定位…'), duration: 0 })
  try {
    const pos = await new Promise((resolve, reject) => {
      navigator.geolocation.getCurrentPosition(resolve, reject, {
        enableHighAccuracy: true, timeout: 15000, maximumAge: 0,
      })
    })
    const d = await api.post(`/api/checkin/enrollments/${enrollmentId}`, {
      lat: pos.coords.latitude,
      lng: pos.coords.longitude,
      accuracy: pos.coords.accuracy || 0,
    }, { skipErrorToast: true })
    tip.close()
    ElMessage.success(tCheckin(d.message))
    return d
  } catch (e) {
    tip.close()
    fail(geoFailText(e, out))
    return null
  } finally {
    signNow.busy = false
    refreshSignNow()
  }
}

/** 「还剩 25 分钟」「还剩 1 小时 20 分」；已过返回空串 */
export function leftText(deadline) {
  const ms = parseTime(deadline) - serverNow()
  if (!(ms > 0)) return ''
  const m = Math.ceil(ms / 60000)
  if (m < 60) return t('还剩 {0} 分钟', [m])
  return t('还剩 {0} 小时 {1} 分', [Math.floor(m / 60), m % 60])
}
