#!/bin/sh
# nginx 镜像的入口脚本会先跑 /docker-entrypoint.d/ 下的脚本，再起 nginx。
#
# 把这一版前端的 sourcemap 拷进 /sourcemaps（compose 挂的 yvruc_sourcemaps 卷，
# 后端只读挂着同一个卷，用它还原前端报错的堆栈，见 backend/client_errors.py）。
# .map 在镜像构建时已经挪出站点目录（web/Dockerfile），浏览器拿不到。
# 先清掉上一版的：文件名带内容哈希，留着不出错，只是越攒越多。
# 没挂这个卷（单独跑镜像）时什么都不做。
set -eu
[ -d /sourcemaps ] || exit 0
rm -f /sourcemaps/*.map
cp /srv/sourcemaps/*.map /sourcemaps/ 2>/dev/null || true
echo "sourcemaps: $(ls /sourcemaps | wc -l) 份已就位"
