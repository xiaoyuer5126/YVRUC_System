#!/bin/sh
# 检查三份 nginx 站点配置的语法：内测/CI 用的 http 那份、本机调试那份、生产那份；
# 另查生产那份的网关地址（YVRUC_GATEWAY_CIDR）填多个、留空、填错时的表现。
#
# 生产那份平时用不上：页面自检跑的是 http 那份，生产的配置只有真部署时才加载，
# 写错一个分号要等到重启 web 才发作，而那时候平台整个打不开。这里让 nginx 自己
# 读一遍，几十秒的事。
#
# 用与 web 镜像同款的 nginx 镜像跑，模板交给镜像自带的入口脚本展开 ${...}——
# 和线上走的是同一条路，不是另写一份替换规则。
#
# 用法（仓库根目录；要能起容器）：
#   sh scripts/nginxcheck.sh
#
# 生产那份要证书才能过语法检查，这里临时生成一份自签名的，只活在这条命令里。
set -eu

image=nginx:1.31-alpine
repo=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

openssl req -x509 -nodes -days 1 -subj /CN=localhost \
    -keyout "$tmp/privkey.pem" -out "$tmp/fullchain.pem" 2>/dev/null

# 起一个与线上同款的容器跑 nginx。第一个参数是模板，第二个是 YVRUC_GATEWAY_CIDR，
# 其余是交给 nginx 的参数。
run_nginx() {
    template=$1
    gateway=$2
    shift 2
    # 不给 --entrypoint：镜像的入口脚本先跑 /docker-entrypoint.d/ 下的脚本（展开网关
    # 地址、展开模板），再执行 nginx，与线上同一条路。网关那个脚本在线上是构建进镜像的，
    # 这里用的是原版镜像，所以单独挂进去（权限要可执行，入口脚本才会跑它）。
    # 共用片段里 /api/ 的 proxy_pass 直接写了主机名 backend，nginx -t 也要能解析它，
    # 所以给两个服务名各挂一条主机记录指向本机——这里只查语法，不转发请求。
    # HTTPS_HOST_PORT 是生产那份里 80 跳转用的端口，生产由 compose 传进去；
    # 不给的话入口脚本不替换它，nginx 会把 ${HTTPS_HOST_PORT} 当成未知变量拒绝启动。
    docker run --rm \
        -e YVRUC_TRUSTED_PROXY_CIDR=172.30.0.0/16 \
        -e YVRUC_GATEWAY_CIDR="$gateway" \
        -e HTTPS_HOST_PORT=443 \
        --add-host backend:127.0.0.1 \
        --add-host glitchtip:127.0.0.1 \
        -v "$repo/$template:/etc/nginx/templates/default.conf.template:ro" \
        -v "$repo/web/nginx-shared.conf:/etc/nginx/snippets/yvruc-shared.conf:ro" \
        -v "$repo/web/gateway-cidr.sh:/docker-entrypoint.d/05-yvruc-gateway.sh:ro" \
        -v "$tmp:/etc/nginx/certs:ro" \
        "$image" nginx "$@"
}

check() {
    printf '\n== %s\n' "$1"
    run_nginx "$1" 10.21.35.0/24 -t
}

# 挂进来的脚本要保留可执行位（git 里是 755）；没有的话入口脚本只会跳过它，
# 生产那份 include 的文件不存在，下面第一项就会报错
[ -x "$repo/web/gateway-cidr.sh" ] || { echo "web/gateway-cidr.sh 没有可执行权限" >&2; exit 1; }

check web/nginx-https.conf.template
check web/nginx.conf.template
check web/nginx-local.conf.template

# 网关地址填多个：每项各生成一行 set_real_ip_from，nginx 能起来
printf '\n== web/nginx-https.conf.template（网关填多个）\n'
dump=$(run_nginx web/nginx-https.conf.template '10.21.35.0/24, 10.172.0.141 2001:da8::/32' -T)
for want in 10.21.35.0/24 10.172.0.141 2001:da8::/32; do
    printf '%s\n' "$dump" | grep -qx "set_real_ip_from $want;" \
        || { echo "展开后的配置里没有 set_real_ip_from $want" >&2; exit 1; }
done
echo "三个网关地址都已展开"

# 留空：按默认 10.21.35.0/24
printf '\n== web/nginx-https.conf.template（网关留空）\n'
run_nginx web/nginx-https.conf.template '' -T | grep -qx 'set_real_ip_from 10.21.35.0/24;' \
    || { echo "留空时没有按默认 10.21.35.0/24 展开" >&2; exit 1; }
echo "留空按默认网段"

# 填错：容器起不来，报错里写明是哪一项；0.0.0.0/0 不允许
for bad in '10.21.35.0/24,10.172.0.300' '0.0.0.0/0'; do
    printf '\n== web/nginx-https.conf.template（网关填错：%s）\n' "$bad"
    if err=$(run_nginx web/nginx-https.conf.template "$bad" -t 2>&1); then
        echo "填了不合法的 $bad，nginx 却起来了" >&2; exit 1
    fi
    printf '%s\n' "$err" | grep 'YVRUC_GATEWAY_CIDR 配置错误' \
        || { printf '%s\n' "$err" >&2; echo "失败了，但报错里没写明是网关配置的问题" >&2; exit 1; }
done

printf '\n三份配置都通过了，网关多值、留空、填错三种情况也符合预期\n'
