#!/bin/sh
# nginx 镜像的入口脚本会先跑 /docker-entrypoint.d/ 下的脚本（按文件名排序），
# 再起 nginx；本脚本挂成 05-...，排在展开模板（20-envsubst-on-templates）之前。
#
# 把 YVRUC_GATEWAY_CIDR 展开成若干行 set_real_ip_from，写到
# /etc/nginx/snippets/yvruc-gateway.conf，由生产那份配置
# （nginx-https.conf.template）include。内测与本机调试的配置不 include 它，
# 写出来也不生效。
#
# 为什么不直接在模板里写 set_real_ip_from ${YVRUC_GATEWAY_CIDR}：模板替换只会
# 原样塞进一行，set_real_ip_from 一行只认一个地址，填两个 nginx 就起不来。
#
# 写法：逗号或空格分隔，每项是一个 IPv4/IPv6 地址或网段，如
#   YVRUC_GATEWAY_CIDR=10.21.35.0/24,10.172.0.141
# 留空按 10.21.35.0/24。任何一项不合法就报错退出，入口脚本随之退出，容器起不来，
# 日志里写明是哪一项——不让 nginx 带着半截配置起来、也不让它报一句看不懂的错。
# 不接受 /0（0.0.0.0/0、::/0）：等于谁都能自报 X-Forwarded-For，伪造 IP、
# 绕过登录限流。
set -eu
# 输入里万一有 * 之类，不让 shell 当通配符展开成文件名
set -f

out=${YVRUC_GATEWAY_SNIPPET:-/etc/nginx/snippets/yvruc-gateway.conf}
raw=${YVRUC_GATEWAY_CIDR:-}
# 去掉只有空白和逗号的情况，按留空处理
case "$(printf '%s' "$raw" | tr -d ' ,\t')" in
    '') raw=10.21.35.0/24 ;;
esac

die() {
    echo "YVRUC_GATEWAY_CIDR 配置错误：$1" >&2
    echo "  写法：逗号或空格分隔的 IP 地址或网段，如 10.21.35.0/24,10.172.0.141" >&2
    exit 1
}

# 十进制整数且在 [lo, hi] 内；不收前导零（避免 010 这类被不同程序读成八进制）
in_range() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        0?*) return 1 ;;
    esac
    [ "${#1}" -le 3 ] && [ "$1" -ge "$2" ] && [ "$1" -le "$3" ]
}

valid_ipv4() {
    case "$1" in *[!0-9.]*|*..*|.*|*.) return 1 ;; esac
    old_ifs=$IFS; IFS=.
    # shellcheck disable=SC2086
    set -- $1
    IFS=$old_ifs
    [ "$#" -eq 4 ] || return 1
    for octet; do in_range "$octet" 0 255 || return 1; done
}

valid_ipv6() {
    case "$1" in *[!0-9a-fA-F:]*|*:::*) return 1 ;; *:*:*) ;; *) return 1 ;; esac
    # 最多一处 ::，每段最多 4 位十六进制
    rest=${1#*::}
    case "$rest" in *::*) return 1 ;; esac
    old_ifs=$IFS; IFS=:
    # shellcheck disable=SC2086
    set -- $1
    IFS=$old_ifs
    [ "$#" -le 8 ] || return 1
    for group; do [ "${#group}" -le 4 ] || return 1; done
}

lines=''
count=0
for item in $(printf '%s' "$raw" | tr ',' ' '); do
    addr=${item%/*}
    has_prefix=0
    case "$item" in */*) has_prefix=1; prefix=${item#*/} ;; esac
    if valid_ipv4 "$addr"; then
        max=32
    elif valid_ipv6 "$addr"; then
        max=128
    else
        die "「$item」不是 IP 地址或网段"
    fi
    if [ "$has_prefix" = 1 ]; then
        in_range "$prefix" 0 "$max" || die "「$item」的掩码位数要在 1～$max 之间"
        [ "$prefix" -gt 0 ] || die "「$item」等于信任所有来源，谁都能伪造 IP，不允许"
    fi
    lines="${lines}set_real_ip_from $item;
"
    count=$((count + 1))
done

mkdir -p "$(dirname "$out")"
printf '# 由 /docker-entrypoint.d/05-yvruc-gateway.sh 按 YVRUC_GATEWAY_CIDR 生成，改 .env 后重建 web 容器\n%s' "$lines" > "$out"
echo "gateway: 信任 $count 个网关地址/网段的 X-Forwarded-For：$(printf '%s' "$lines" | sed 's/set_real_ip_from //; s/;$//' | tr '\n' ' ')"
