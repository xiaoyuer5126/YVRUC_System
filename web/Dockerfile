# 前端镜像：Node 构建 Vite 产物 → nginx 托管并反代 API
FROM node:20-alpine AS build

# 默认走国内镜像；海外机器（CI）构建时传 --build-arg NPM_REGISTRY=https://registry.npmjs.org
ARG NPM_REGISTRY=https://registry.npmmirror.com

WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --registry=$NPM_REGISTRY --no-audit --no-fund

COPY web/ ./
# 构建出的 .map 挪出 dist：站点目录里不能有它（公开 sourcemap 等于公开整份前端
# 源码），只拷给后端还原报错堆栈用，见 web/sourcemaps.sh
RUN npm run build \
 && mkdir -p /src/sourcemaps \
 && find dist -name '*.map' -exec mv {} /src/sourcemaps/ \; \
 && ! find dist -name '*.map' | grep -q .


# 主线版 nginx：安全修复随版本发布，扫描器按 Server 头里的版本号匹配 CVE，
# 版本停在旧的一批会被整批记成漏洞；HTTP/2 头部压缩炸弹的 max_headers 也是
# 1.29.8 起才有的。
FROM nginx:1.31-alpine

# 站点主体：三份形态配置都 include /etc/nginx/snippets/yvruc-shared.conf
COPY web/nginx-shared.conf /etc/nginx/snippets/yvruc-shared.conf
# 默认进镜像的是 http 80 那份（内测与 CI 用，内测时前面是宿主机上的全局 nginx）。
# 另两种形态把各自的配置挂到 /etc/nginx/templates/default.conf.template 顶掉它：
# 生产由 docker-compose.prod.yml 挂 nginx-https.conf.template（连同证书），
# 本机调试由 docker-compose.local.yml 挂 nginx-local.conf.template。
# 文件名带 .template：nginx 入口脚本启动时把 ${...} 换成环境变量再写到
# /etc/nginx/conf.d/default.conf（YVRUC_TRUSTED_PROXY_CIDR 见 compose）
COPY web/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /src/web/dist /usr/share/nginx/html
COPY --from=build /src/sourcemaps /srv/sourcemaps
COPY --chmod=755 web/sourcemaps.sh /docker-entrypoint.d/40-yvruc-sourcemaps.sh
# 生产配置信任的网关地址：按 YVRUC_GATEWAY_CIDR（可多个）生成 set_real_ip_from，
# 要排在展开模板（20-envsubst-on-templates）之前，见脚本开头
COPY --chmod=755 web/gateway-cidr.sh /docker-entrypoint.d/05-yvruc-gateway.sh

# 内测与本机调试监听 80，生产监听 443。两个都声明，用哪个形态都不用改镜像。
EXPOSE 80 443
