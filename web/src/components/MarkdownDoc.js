/** 把一段 markdown 渲染成页面：用户协议、隐私政策这类整页的说明文字。
 *
 *  自己解析、用 h() 一个个生成元素，文字一律作为文本节点放进去，不拼 HTML
 *  字符串：正文里就算写了 <script>，显示出来也只是这几个字。
 *
 *  认得的写法：# 到 #### 标题；空行分段；「- 」「* 」「1. 」列表（一层）；
 *  「> 」引用，第一行是 [!NOTE] [!TIP] [!IMPORTANT] [!WARNING] [!CAUTION]
 *  时显示成提示框；单独一行 --- 是分隔线；行内 **粗体** *斜体* `代码`
 *  [文字](网址)。网址只认 http(s)://、mailto: 和站内的 / 开头，别的照原样
 *  显示成文字。认不得的写法照原样显示，不会吞字。
 */
import { defineComponent, h } from 'vue'

const CALLOUTS = {
  NOTE: '说明', TIP: '提示', IMPORTANT: '重要', WARNING: '注意', CAUTION: '警告',
}
const CJK = /[⺀-鿿＀-￯　-〿]/

/** 同一段里折行的几行接起来：中文之间不加空格，西文之间加一个 */
function joinLines(lines) {
  return lines.reduce((acc, line) => {
    if (!acc) return line
    const glue = CJK.test(acc.slice(-1)) || CJK.test(line[0]) ? '' : ' '
    return acc + glue + line
  }, '')
}

function safeHref(url) {
  return /^(https?:\/\/|mailto:|\/(?!\/))/i.test(url) ? url : ''
}

// 行内记号，按出现的先后取最早的一个；同一位置上 ** 比 * 先认
const INLINE = /(\\[\\`*_[\]()#>-])|(`[^`]+`)|(\*\*[^*]+?\*\*)|(\*[^*\s][^*]*?\*)|(\[[^\]]+\]\([^)\s]+\))/

export function inline(text) {
  const out = []
  let rest = text
  while (rest) {
    const m = INLINE.exec(rest)
    if (!m) { out.push(rest); break }
    if (m.index) out.push(rest.slice(0, m.index))
    const [tok, esc, code, bold, em, link] = m
    if (esc) out.push(esc.slice(1))
    else if (code) out.push(h('code', code.slice(1, -1)))
    else if (bold) out.push(h('strong', inline(bold.slice(2, -2))))
    else if (em) out.push(h('em', inline(em.slice(1, -1))))
    else if (link) {
      const [, label, url] = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(link)
      const href = safeHref(url)
      out.push(href
        ? h('a', { href, ...(href.startsWith('/') ? {} : { target: '_blank', rel: 'noopener noreferrer' }) },
          inline(label))
        : tok)
    }
    rest = rest.slice(m.index + tok.length)
  }
  return out
}

/** 拆成块：{ type, ... }。只做这几页用得上的那些写法。 */
export function parse(src) {
  const lines = String(src || '').replace(/\r\n?/g, '\n').split('\n')
  const blocks = []
  let i = 0
  const isBlank = l => !l.trim()
  const isList = l => /^\s*([-*+]|\d+[.)])\s+/.test(l)
  const startsBlock = l => /^(#{1,6}\s|>|\s*(-{3,}|\*{3,}|_{3,})\s*$)/.test(l) || isList(l)
  while (i < lines.length) {
    const line = lines[i]
    if (isBlank(line)) { i++; continue }
    let m
    if ((m = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line))) {
      blocks.push({ type: 'heading', level: Math.min(m[1].length, 4), text: m[2] })
      i++
    } else if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      blocks.push({ type: 'hr' })
      i++
    } else if (line.startsWith('>')) {
      const quoted = []
      while (i < lines.length && lines[i].startsWith('>')) {
        quoted.push(lines[i].replace(/^>\s?/, ''))
        i++
      }
      const kind = /^\[!(\w+)\]\s*$/.exec(quoted[0] || '')
      const callout = kind && CALLOUTS[kind[1].toUpperCase()] ? kind[1].toUpperCase() : ''
      blocks.push({ type: 'quote', callout, blocks: parse((callout ? quoted.slice(1) : quoted).join('\n')) })
    } else if (isList(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line)
      const items = []
      while (i < lines.length && !isBlank(lines[i])) {
        const l = lines[i]
        if (isList(l)) items.push([l.replace(/^\s*([-*+]|\d+[.)])\s+/, '')])
        else if (startsBlock(l)) break
        else items[items.length - 1].push(l.trim())      // 列表项折到下一行的
        i++
      }
      blocks.push({ type: 'list', ordered, items: items.map(joinLines) })
    } else {
      const para = []
      while (i < lines.length && !isBlank(lines[i]) && !startsBlock(lines[i])) {
        para.push(lines[i].trim())
        i++
      }
      blocks.push({ type: 'para', text: joinLines(para) })
    }
  }
  return blocks
}

function render(blocks) {
  return blocks.map((b) => {
    switch (b.type) {
      case 'heading': return h(`h${b.level}`, inline(b.text))
      case 'hr': return h('hr')
      case 'list': return h(b.ordered ? 'ol' : 'ul', b.items.map(t => h('li', inline(t))))
      case 'quote':
        return b.callout
          ? h('div', { class: ['md-callout', `md-callout-${b.callout.toLowerCase()}`] },
            [h('div', { class: 'md-callout-title' }, CALLOUTS[b.callout]), ...render(b.blocks)])
          : h('blockquote', render(b.blocks))
      default: return h('p', inline(b.text))
    }
  })
}

export default defineComponent({
  name: 'MarkdownDoc',
  props: { source: { type: String, default: '' } },
  setup(props) {
    return () => h('div', { class: 'md-doc' }, render(parse(props.source)))
  },
})
