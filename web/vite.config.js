import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发期 npm run dev 走 5173，/api 代理到 FastAPI(8000)；
// 生产 npm run build 出 dist，由 web 容器的 nginx 托管，/api 反代到 backend。

// 构建号：同一个值既编进 bundle（__BUILD_ID__），又单独落一份 version.json。
// 页面拿手里的号跟服务器上的比，就知道自己是不是旧版——见 src/version.js。
const BUILD_ID = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '')

// 首页兜底与启动诊断（web/boot/boot.js）原样内联进 index.html，排在所有脚本和
// 样式之前。CSP 的 script-src 只放本站文件，内联脚本靠 'sha256-…' 放行：这段
// 文字改一个字节 hash 就变，浏览器会直接拦掉它，白屏时也就没有兜底了。所以
// 构建时算一遍，web/nginx-shared.conf 里没有这个值就让构建失败，并给出该填的值。
function bootScript() {
  const read = name => readFileSync(new URL(name, import.meta.url), 'utf8')
  return {
    name: 'yvruc-boot',
    transformIndexHtml: {
      order: 'post',
      handler(html) {
        // 换行统一成 LF：Windows 上 core.autocrlf 检出的是 CRLF，hash 会跟着变
        const code = read('./boot/boot.js').replace(/\r\n/g, '\n')
        if (/<\/script/i.test(code)) throw new Error('web/boot/boot.js 里不能出现 </script')
        const hash = `'sha256-${createHash('sha256').update(code, 'utf8').digest('base64')}'`
        if (!read('./nginx-shared.conf').includes(hash)) {
          throw new Error(`web/boot/boot.js 改过了：把 web/nginx-shared.conf 里 CSP 的 script-src 换成 ${hash}`)
        }
        const mark = /<!-- yvruc-boot[^>]*-->/
        if (!mark.test(html)) throw new Error('web/index.html 里找不到 <!-- yvruc-boot --> 占位')
        return html.replace(mark, () => `<script>${code}</script>`)
      },
    },
  }
}

export default defineConfig({
  define: { __BUILD_ID__: JSON.stringify(BUILD_ID) },
  plugins: [vue(), bootScript(), {
    name: 'yvruc-build-id',
    generateBundle() {
      // 落在 dist 根下而不是 /assets/：那里是按内容哈希命名的永久缓存
      this.emitFile({ type: 'asset', fileName: 'version.json',
                      source: JSON.stringify({ build: BUILD_ID }) })
    },
  }],
  build: {
    // 打包目标降到 iOS 13 / Safari 13：Vite 默认是 safari14，产物里会留下
    // ?? ?. 数字分隔符 1_000 这类写法，iOS 13 的浏览器整段脚本读不懂。
    // 只出一份包、所有人用同一份，不用 @vitejs/plugin-legacy 出两套
    target: ['es2019', 'safari13', 'chrome87', 'edge88', 'firefox78'],
    // 出 sourcemap 但 js 末尾不写 sourceMappingURL：浏览器不会去要它。web 镜像
    // 构建时再把 .map 挪出站点目录（web/Dockerfile），只给后端还原前端报错的
    // 堆栈用（backend/client_errors.py）。公开出去等于把整份前端源码送出去
    sourcemap: 'hidden',
    rollupOptions: {
      output: {
        // 几个大依赖各自成一个文件，不跟页面代码编在一起。
        //
        // 不这样分：echarts 并进「数据总览」、zxing 并进「我的报名」、
        // element-plus 并进入口文件，页面代码改一行哈希就全变，浏览器得把
        // 一两兆重新下一遍。各自成包之后，这几个文件只在升级依赖时才变。
        manualChunks: {
          vue: ['vue', 'vue-router'],
          'element-plus': ['element-plus', '@element-plus/icons-vue'],
          echarts: ['echarts'],
          leaflet: ['leaflet'],
          zxing: ['@zxing/browser'],
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
})
