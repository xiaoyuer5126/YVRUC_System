/** 活动基本信息表单的共享逻辑：空表单、校验、提交体。
 *
 * 新建与「编辑基本信息」共用，配合 components/ActivityForm.vue。
 * 分开放是因为 <script setup> 里不能导出具名函数。
 */

export function emptyActivity() {
  return {
    title: '', organizer: '', co_organizer: '', recruit_mode: 'instant', location: '', location_point: null,
    contacts: [{ name: '', phone: '' }], intro: '',
    volunteer_requirement: '', precautions: '', volunteer_benefit: '', contact_group_qr: '',
    recruit_campuses: [], recruit_stages: [], recruit_colleges: [],
    // 补记录活动（不公开招募）自己的活动时间：它没有场次可算，可以有好几段
    held_periods: [],
    // 报酬方式（hours 仅记志愿时长 / whole 整场统一选择 / position 按岗位分别选择）
    pay_mode: 'hours', pay_note: '',
  }
}

/** 活动的报酬方式，顺序即表单里的顺序。label 也用在「时长管理」页顶部那一行。 */
export const PAY_MODES = [
  { code: 'hours', label: '仅记志愿时长', desc: '全部时长记为志愿时长' },
  { code: 'whole', label: '整场统一选择',
    desc: '志愿者确认时长时选择一次，本活动全部时长统一记为志愿时长或按劳务计' },
  { code: 'position', label: '按岗位分别选择',
    desc: '在岗位、培训和彩排上分别开启可选劳务，由志愿者逐段选择' },
]

/** 时长补录（或自行管理）：线下办完、只补记时长的活动。 */
export const RECORD_MODE = 'record'

/** 从活动详情回填表单（编辑用）。 */
export function activityToForm(act) {
  const contacts = Array.isArray(act.contacts) && act.contacts.length
    ? act.contacts.map(c => ({ name: c.name || '', phone: c.phone || '' }))
    : [{ name: '', phone: '' }]
  return {
    title: act.title, organizer: act.organizer || '', recruit_mode: act.recruit_mode,
    co_organizer: act.co_organizer || '',
    location: act.location, location_point: act.location_point || null,
    contacts, intro: act.intro,
    volunteer_requirement: act.volunteer_requirement || '',
    precautions: act.precautions || '',
    volunteer_benefit: act.volunteer_benefit || '',
    contact_group_qr: act.contact_group_qr || '',
    recruit_campuses: act.recruit_campuses || [],
    recruit_stages: act.recruit_stages || [],
    recruit_colleges: act.recruit_colleges || [],
    held_periods: act.held_periods || [],   // iso 带 T，各端都认
    pay_mode: act.pay_mode || 'hours', pay_note: act.pay_note || '',
  }
}

/** 返回第一条错误提示；无错返回 ''。报名时间按 range 一起校验。 */
export function validateActivity(f, range) {
  if (!f.title?.trim()) return '请填写活动名称'
  if (!f.organizer?.trim()) return '请填写组织单位'
  if (!f.recruit_mode) return '请选择活动类型'
  if (!f.location?.trim()) return '请填写活动地点'
  if (!f.contacts?.length) return '请至少添加一位联系人'
  for (const c of f.contacts) {
    if (!c.name?.trim()) return '请填写每位联系人的姓名'
    if (!c.phone?.trim()) return '请填写每位联系人的电话/微信'
  }
  // 补记录活动不公开、不报名：要活动时间，不要报名时间和联络群
  if (f.pay_mode === 'whole' && !f.pay_note?.trim()) return '请填写劳务备注'
  if (f.recruit_mode === RECORD_MODE) {
    if (!f.held_periods?.length) return '请至少填写一段活动时间'
    for (const p of f.held_periods) {
      if (!p.start_time || !p.end_time) return '每段活动时间都要填开始与结束时间'
      if (new Date(p.end_time) <= new Date(p.start_time)) {
        return '活动结束时间要晚于开始时间'
      }
    }
    if (!f.intro?.trim()) return '请填写活动简介'
    return ''
  }
  if (!(range?.length === 2 && range[0] && range[1])) {
    return '请选择报名开始与截止时间'
  }
  if (!f.intro?.trim()) return '请填写活动简介'
  if (!f.volunteer_benefit?.trim()) return '请填写志愿者保障'
  if (!f.contact_group_qr) return '请上传志愿者联络群二维码'
  return ''
}

function toISO(v) {
  if (!v) return null
  const d = v instanceof Date ? v : new Date(v)
  const p = n => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
       + `T${p(d.getHours())}:${p(d.getMinutes())}`
}

export function activityBody(f, range) {
  const contacts = f.contacts.map(c => ({ name: c.name.trim(), phone: c.phone.trim() }))
  if (f.recruit_mode === RECORD_MODE) {
    // 招募相关的字段不发：后端对补记录活动本来也不收
    const { contact_group_qr: _qr, recruit_campuses: _c, recruit_stages: _s,
            recruit_colleges: _cl, ...rest } = f
    return { ...rest, contacts,
             held_periods: (f.held_periods || []).map(p => ({
               start_time: toISO(p.start_time), end_time: toISO(p.end_time) })) }
  }
  const { held_periods: _hp, ...rest } = f
  return { ...rest, contacts, reg_start: toISO(range[0]), reg_end: toISO(range[1]) }
}
