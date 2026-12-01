/** 用户协议与隐私政策。
 *
 *  正文就是同目录下的两份 markdown，换内容只替换文件。改了条款、要每个人
 *  重新同意时，把 LEGAL_VERSION 改成新的一串（习惯写生效日期）：登录后的人
 *  同意过的版本和它对不上，就会弹同意框。只改错别字、不想打扰大家就别动它。
 */
import terms from './terms.md?raw'
import privacy from './privacy.md?raw'

export const LEGAL_VERSION = '2026-12-01'

export const LEGAL_DOCS = {
  terms: { title: '用户协议', path: '/terms', body: terms },
  privacy: { title: '隐私政策', path: '/privacy', body: privacy },
}
