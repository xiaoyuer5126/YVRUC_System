/** 平台设置里可调的规则（/api/auth/constants 的 rules）：锁定小时的默认值与上限、
 *  定位签到半径、签到提醒提前几分钟、候补转正确认时长与夜间不计时起止。管理员在「平台设置」页改，以后端为准。
 *
 *  取到之前先用平台出厂的默认值顶着，免得表单一打开是空的；页面打开时
 *  调一次 loadRules()，几个组件共用一次查询，查失败下次再查。
 *  页面可能放了很久、设置已经改过：要用最新值的地方（如打开生成签到码）
 *  调 loadRules({ fresh: true }) 重拉一次。 */
import { reactive } from 'vue'
import { api } from '../api'

export const rules = reactive({
  lock_hours_default: 12,
  lock_hours_max: 72,
  geo_radius: [200, 30, 3000],      // 默认、最小、最大（米）
  checkin_reminder_minutes: 30,
  checkin_window_pad_minutes: 30,   // 生成签到码时可签时段起止各放宽几分钟
  reg_reminder_minutes: 3,          // 报名开始提醒提前几分钟
  claim_hours_max: 24,              // 校外时长补登单条上限（小时）
  confirm_hours: 2,                 // 候补转正确认时长（小时）
  confirm_quiet: [23, 8],           // 确认窗夜间不计时起止整点
})

let pending = null

export function loadRules({ fresh = false } = {}) {
  if (fresh) pending = null
  pending ||= api.get('/api/auth/constants', { silent: true })
    .then(c => { Object.assign(rules, c.rules || {}) })
    .catch(() => { pending = null })
  return pending
}
