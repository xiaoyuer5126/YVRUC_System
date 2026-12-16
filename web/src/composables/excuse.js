/** 培训/彩排请假与销假：活动页培训条上的「我无法参加 / 销假」和「我的报名」
 *  培训行的「请假 / 销假」走同一套问法。服务岗位不来是退选（名单确认后退出会
 *  记一次），不走这里。
 *
 *  s：{ enrollmentId, name, kind_label, time_text, excused }。
 *  办成了返回 true，本人在弹窗里取消返回 false；调用方据此刷新。 */
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { t, tTime } from '../i18n'

export async function toggleExcuse(s) {
  const url = `/api/activities/enrollments/${s.enrollmentId}/excuse`
  if (s.excused) {
    await api.post(url, { excused: false })
    ElMessage.success(t('已销假'))
    return true
  }
  let reason = ''
  try {
    const r = await ElMessageBox.prompt(
      t('「{0}」{1}。请说明无法参加的原因，负责人会看到。', [s.name, tTime(s.time_text)]),
      t('{0}请假', [t(s.kind_label)]),
      { inputPlaceholder: t('如：与专业课时间冲突'), inputPattern: /.{2,}/,
        inputErrorMessage: t('请简单写一下原因'),
        confirmButtonText: t('提交请假'), cancelButtonText: t('再想想') })
    reason = r.value
  } catch { return false }
  await api.post(url, { excused: true, reason })
  ElMessage.success(t('已请假，负责人会看到'))
  return true
}
