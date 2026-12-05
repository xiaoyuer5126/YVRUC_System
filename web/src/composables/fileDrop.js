import { ElMessage } from 'element-plus'
import { t } from '../i18n'

/**
 * v-file-drop：给一个上传位加上「拖文件进来」和「Ctrl+V 粘贴文件/截图」。
 *
 * 挂在包住上传控件的那个元素上（可以连同旁边的文字输入框一起包进来）。拖进来、粘进来的
 * 文件塞回元素里那个 <input type="file">，派发 change 事件，和点按钮选文件走同一条路：
 * el-upload 的张数（limit / on-exceed）、单选只取第一个、on-change / before-upload /
 * http-request 里的格式和大小检查与提示都照旧。这里只先按 input 的 accept 筛一遍格式：
 * 点按钮时系统选文件框已经按 accept 筛过，拖拽和粘贴没有这一道，不筛就会把不收的格式送进去。
 *
 * 值（都可省，直接写 v-file-drop 即可）：
 *   paste    粘贴在哪里生效。鼠标停在这个元素上时总是归它（指着哪个框就粘进哪个框，
 *            不用先点一下；人粘贴时会下意识把鼠标挪到要放的地方）。此外 true（默认）：
 *            焦点在这个元素里面时（含里面的输入框）；
 *            'dialog'：焦点在所在弹窗/抽屉里任意位置时，给只有一个上传位、没有专门输入框的弹窗用；
 *            false：不接粘贴。
 *   input    往哪个文件框里塞：选择器，或 files => 元素（返回空就用默认）。默认是元素里第一个文件框。
 *   onFiles  不塞文件框，直接把文件交给它（文件框在别的组件里、点按钮前还要先问一句的地方用）。
 *   accept   配 onFiles 用：收哪些格式，写法同 input 的 accept。
 *   disabled 为真时不接（正在上传等）。
 *
 * 粘贴时剪贴板里有文字就照常粘文字、不当附件：从 Excel、Word、网页复制内容时剪贴板里
 * 往往还带一张图，要是不这样，往输入框里粘一段表格会变成传了一张图片。
 * 手机上没有拖拽，粘贴也基本拿不到文件，点按钮选文件不受影响。
 */

const OPTS = Symbol('fileDrop')
/** 鼠标正停在上面的那个上传位；粘贴先归它 */
let hovered = null

function optsOf(el) {
  const v = el[OPTS].value
  return v && typeof v === 'object' ? v : {}
}

function hasFiles(e) {
  return [...(e.dataTransfer?.types || [])].includes('Files')
}

function targetInput(el, files) {
  const o = optsOf(el)
  let input = null
  if (typeof o.input === 'function') input = o.input(files)
  else if (typeof o.input === 'string') input = el.querySelector(o.input)
  return input || el.querySelector('input[type=file]')
}

function enabled(el) {
  const o = optsOf(el)
  if (o.disabled) return false
  if (o.onFiles) return true
  const input = targetInput(el, [])
  return !!input && !input.disabled
}

/** 和 el-upload 拖拽模式的 accept 判断一样：.扩展名、type/*、完整 MIME 三种写法。 */
export function acceptOk(file, accept) {
  if (!accept) return true
  const name = file.name.toLowerCase()
  const type = (file.type || '').toLowerCase()
  const base = type.replace(/\/.*$/, '')
  return accept.split(',').map(s => s.trim().toLowerCase()).filter(Boolean).some(a => {
    if (a.startsWith('.')) return name.endsWith(a)
    if (a.endsWith('/*')) return base === a.slice(0, -2)
    return type === a
  })
}

function pad(n) { return String(n).padStart(2, '0') }

/** 截图粘进来浏览器一律叫 image.png，几张都同名；按粘贴时刻起个名字，列表里分得清。 */
function nameShots(files) {
  const d = new Date()
  const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}`
    + `-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`
  return files.map((f, i) => {
    if (!/^image\.(png|jpe?g|gif|webp)$/i.test(f.name)) return f
    const ext = f.name.split('.').pop().toLowerCase()
    const suffix = files.length > 1 ? `-${i + 1}` : ''
    return new File([f], `${t('截图')}-${stamp}${suffix}.${ext}`,
                    { type: f.type, lastModified: f.lastModified })
  })
}

function deliver(el, raw) {
  const o = optsOf(el)
  if (!raw.length || !enabled(el)) return
  const input = o.onFiles ? null : targetInput(el, raw)
  const accept = o.onFiles ? o.accept : input?.accept
  const ok = raw.filter(f => acceptOk(f, accept))
  const bad = raw.filter(f => !acceptOk(f, accept))
  if (bad.length) {
    ElMessage.warning(t('不支持这种格式：{0}', [bad.map(f => f.name).join('、')]))
  }
  if (!ok.length) return
  if (o.onFiles) return o.onFiles(ok)
  if (!input) return
  const dt = new DataTransfer()
  for (const f of ok) dt.items.add(f)
  input.files = dt.files
  input.dispatchEvent(new Event('change', { bubbles: true }))
}

/** 剪贴板里要当附件的文件；有文字（表格、网页内容）就不算，照常粘文字。 */
function pastedFiles(e) {
  const cd = e.clipboardData
  if (!cd) return []
  if ((cd.getData('text/plain') || '').trim()) return []
  return [...(cd.files || [])]
}

function onPaste(el, e) {
  if (e.defaultPrevented || !enabled(el)) return
  const files = pastedFiles(e)
  if (!files.length) return
  e.preventDefault()
  deliver(el, nameShots(files))
}

function setActive(el, on) {
  el.setAttribute('data-file-drop', on ? 'active' : '')
}

export const vFileDrop = {
  mounted(el, binding) {
    el[OPTS] = { value: binding.value, depth: 0 }
    // 用属性不用 class：挂在组件上时，组件自己的 class 绑定一更新就会把加上的 class 冲掉
    el.setAttribute('data-file-drop', '')
    const s = el[OPTS]
    s.enter = e => {
      if (!hasFiles(e) || !enabled(el)) return
      e.preventDefault()
      s.depth += 1
      setActive(el, true)
    }
    s.over = e => {
      if (!hasFiles(e) || !enabled(el)) return
      e.preventDefault()
      e.dataTransfer.dropEffect = 'copy'
    }
    s.leave = e => {
      if (!hasFiles(e)) return
      s.depth = Math.max(0, s.depth - 1)
      if (!s.depth) setActive(el, false)
    }
    s.drop = e => {
      if (!hasFiles(e)) return
      e.preventDefault()
      e.stopPropagation()
      s.depth = 0
      setActive(el, false)
      deliver(el, [...e.dataTransfer.files])
    }
    s.paste = e => {
      const mode = optsOf(el).paste ?? true
      if (mode === false) return
      if (hovered === el) return onPaste(el, e)
      if (hovered && (optsOf(hovered).paste ?? true) !== false) return
      if (mode === 'dialog') {
        const box = el.closest('.el-overlay, .el-dialog, .el-drawer')
        if (!box || !box.contains(e.target)) return
        // 焦点落在同一弹窗里另一个上传位（含它的输入框）上时，归那一个
        const zone = e.target.closest?.('[data-file-drop]')
        if (zone && zone !== el) return
      } else if (!el.contains(e.target)) return
      onPaste(el, e)
    }
    s.mouseIn = () => { hovered = el }
    s.mouseOut = () => { if (hovered === el) hovered = null }
    el.addEventListener('mouseenter', s.mouseIn)
    el.addEventListener('mouseleave', s.mouseOut)
    el.addEventListener('dragenter', s.enter)
    el.addEventListener('dragover', s.over)
    el.addEventListener('dragleave', s.leave)
    el.addEventListener('drop', s.drop)
    // 挂在 document 上统一判断范围：'dialog' 时焦点可能在弹窗里这个元素之外的地方。
    // 元素里面的输入框先收到事件，冒泡到这里时 defaultPrevented 能挡住重复处理
    document.addEventListener('paste', s.paste)
  },
  updated(el, binding) {
    el[OPTS].value = binding.value
  },
  beforeUnmount(el) {
    const s = el[OPTS]
    if (hovered === el) hovered = null
    el.removeEventListener('mouseenter', s.mouseIn)
    el.removeEventListener('mouseleave', s.mouseOut)
    el.removeEventListener('dragenter', s.enter)
    el.removeEventListener('dragover', s.over)
    el.removeEventListener('dragleave', s.leave)
    el.removeEventListener('drop', s.drop)
    document.removeEventListener('paste', s.paste)
  },
}

/**
 * 文件拖到上传位以外的地方松手，浏览器默认会在当前标签页打开这个文件，正在填的表单
 * 就没了。整页挡掉这一下：上传位自己已经处理过的（defaultPrevented）和原生文件框不管。
 */
export function guardStrayDrops() {
  const stray = e => {
    if (!hasFiles(e) || e.defaultPrevented) return
    if (e.target instanceof HTMLInputElement && e.target.type === 'file') return
    e.preventDefault()
    if (e.type === 'dragover') e.dataTransfer.dropEffect = 'none'
  }
  window.addEventListener('dragover', stray)
  window.addEventListener('drop', stray)
}
