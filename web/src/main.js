// 老浏览器补丁必须最先执行，见 polyfills.js
import './polyfills'
import { computed, createApp } from 'vue'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import App from './App.vue'
import * as icons from './icons'
import { elLocale } from './i18n'
import { installErrorReport } from './errorReport'
import { router } from './router'
import { watchVersion } from './version'
import { vFileDrop, guardStrayDrops } from './composables/fileDrop'
import './styles.css'

const app = createApp(App)
// 最先装上：后面注册组件、挂载时抛的错也要报得出来
installErrorReport(app)
// 图标在 icons.js 里逐个列出，那里写了为什么不整包注册
for (const [name, comp] of Object.entries(icons)) {
  app.component(name, comp)
}
// Element Plus 自己的语言包（日期选择器、分页、表格空态、确认框的「确定/取消」）
// 挂在应用这一层，并且传的是 computed：切换语言时就地换掉，不必刷新页面。
// ElMessageBox / ElMessage 是用函数调起、挂在应用上下文上的，只认应用这一层的
// 配置；要是只在 App.vue 里包一层 el-config-provider，它们拿不到切换后的语言。
app.use(ElementPlus, computed(() => ({ locale: elLocale.value })))
app.use(router)
// 所有上传位共用的拖拽、粘贴上传（composables/fileDrop.js）
app.directive('file-drop', vFileDrop)
guardStrayDrops()
app.mount('#app')
// 告诉首页里的兜底脚本主程序起来了，它就不再计时（web/boot/boot.js）
window.__yvrucBoot?.mounted()
watchVersion()
