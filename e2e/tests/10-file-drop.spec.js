// 上传位的拖拽、粘贴（v-file-drop）：截图粘进意见反馈正文框就成了截图附件；剪贴板里带文字时
// 照常粘文字不当附件；文件拖到上传位上松手即上传，格式不收的提示、不进列表。
// 校外时长补登里截图粘进服务描述框归到证明材料，照片拖到「活动照片」那一格。
// 鼠标停在哪个上传框上，Ctrl+V 就粘进哪个框。都只放进待提交列表，不点提交，不改数据。
import { test, expect, api, login, ADMIN_ID, dialog, toast, PNG } from '../lib.js'

let studentId

test.beforeAll(async () => {
  const admin = await login(ADMIN_ID)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  // 资料不全的人一进页面就被「完善个人信息」挡住
  const hit = users.find(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  expect(hit, '演示数据里没有资料齐全的学生').toBeTruthy()
  studentId = hit.student_id
})

/**
 * 在 target 上派发粘贴事件，剪贴板里放 files（[名字, MIME]，内容都是 1×1 的 PNG）和文字 text。
 * 返回事件有没有被拦下（拦下 = 当附件处理，没拦 = 浏览器照常粘文字）。
 */
async function paste(target, files, text = '') {
  return target.evaluate((el, [b64, files, text]) => {
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0))
    const dt = new DataTransfer()
    for (const [name, type] of files) dt.items.add(new File([bytes], name, { type }))
    if (text) dt.setData('text/plain', text)
    el.focus()
    const e = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true })
    el.dispatchEvent(e)
    return e.defaultPrevented
  }, [PNG.toString('base64'), files, text])
}

/** 把文件拖到 target 上松手：dragenter → dragover → drop，和真拖一样的事件顺序。 */
async function drop(target, files) {
  await target.evaluate((el, [b64, files]) => {
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0))
    const dt = new DataTransfer()
    for (const [name, type] of files) dt.items.add(new File([bytes], name, { type }))
    for (const type of ['dragenter', 'dragover', 'drop']) {
      el.dispatchEvent(new DragEvent(type, { dataTransfer: dt, bubbles: true, cancelable: true }))
    }
  }, [PNG.toString('base64'), files])
}

test('意见反馈：截图粘进正文框成为附件，带文字的照常粘文字，拖进来的也收', async ({ asUser }) => {
  const page = await asUser(studentId)
  await page.goto('/square')
  await page.getByTitle('意见反馈').first().click()
  const box = dialog(page, '意见反馈')
  await expect(box).toBeVisible()
  const text = box.locator('textarea').first()
  const shots = box.locator('.el-upload-list__item')

  // 纯截图：拦下来当附件，正文框里什么都不多
  expect(await paste(text, [['image.png', 'image/png']])).toBe(true)
  await expect(shots).toHaveCount(1)
  await expect(text).toHaveValue('')

  // 剪贴板里有文字（从 Excel、Word 复制时会顺带一张图）：不拦，照常粘文字
  expect(await paste(text, [['image.png', 'image/png']], '第一行\t第二列')).toBe(false)
  await expect(shots).toHaveCount(1)

  // 拖一张图到正文框上：同样进截图列表
  await drop(text, [['界面.png', 'image/png']])
  await expect(shots).toHaveCount(2)
  await expect(box.locator('[data-file-drop=active]')).toHaveCount(0)

  // 格式不收的：提示，不进列表
  await drop(text, [['说明.pdf', 'application/pdf']])
  await toast(page, '不支持这种格式')
  await expect(shots).toHaveCount(2)
})

test('志愿问题：附件收 PDF 和截图，切回平台问题只留截图', async ({ asUser }) => {
  const page = await asUser(studentId)
  await page.goto('/square')
  await page.getByTitle('意见反馈').first().click()
  const box = dialog(page, '意见反馈')
  await box.getByText('反馈志愿问题').click()
  await expect(box.getByText('附件（可选')).toBeVisible()
  const text = box.locator('textarea').first()
  const items = box.locator('.el-upload-list__item')

  await drop(text, [['活动安排.pdf', 'application/pdf']])
  expect(await paste(text, [['image.png', 'image/png']])).toBe(true)
  await expect(items).toHaveCount(2)
  await expect(items.first()).toContainText('活动安排.pdf')

  await box.getByText('反馈平台问题').click()
  await toast(page, '平台问题只能附截图')
  await expect(items).toHaveCount(1)
})

test('校外时长补登：截图粘进服务描述归证明材料，照片拖到活动照片那一格', async ({ asUser }) => {
  const page = await asUser(studentId)
  await page.goto('/hours')
  await page.getByRole('button', { name: '登记校外活动' }).click()
  const box = dialog(page, '登记校外活动')
  await expect(box).toBeVisible()
  const item = label => box.locator('.el-form-item')
    .filter({ has: page.locator('.el-form-item__label', { hasText: label }) })

  expect(await paste(item('服务描述').locator('textarea'), [['image.png', 'image/png']])).toBe(true)
  await expect(item('证明材料').locator('.el-upload-list__item')).toHaveCount(1)
  await expect(item('活动照片').locator('.el-upload-list__item')).toHaveCount(0)

  await drop(item('活动照片'), [['现场.png', 'image/png'], ['合影.png', 'image/png']])
  await expect(item('活动照片').locator('.el-upload-list__item')).toHaveCount(2)
  await expect(item('证明材料').locator('.el-upload-list__item')).toHaveCount(1)

  // 鼠标指着哪个框就粘进哪个框：焦点还在服务描述框里（那里粘本该归证明材料），
  // 鼠标停在活动照片的加号卡片上，就归活动照片
  const photoCard = item('活动照片').locator('.el-upload--picture-card')
  await photoCard.hover()
  await expect(photoCard).toContainText('粘贴到这里')
  expect(await paste(item('服务描述').locator('textarea'), [['image.png', 'image/png']])).toBe(true)
  await expect(item('活动照片').locator('.el-upload-list__item')).toHaveCount(3)
  await expect(item('证明材料').locator('.el-upload-list__item')).toHaveCount(1)
})
