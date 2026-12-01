#!/usr/bin/env bash
# 启动钩子（04）：当 WOC_DISABLE_AUDIO=1 时，停用 kclient + pulseaudio，
# 由容器内 nginx 直接提供 /vnc/ 静态文件（/usr/share/kasmvnc/www/）并令 /audio/ 返回 503。
# /websockify 仍由原有 nginx 规则反代到 127.0.0.1:6901。
# 当 WOC_DISABLE_AUDIO != 1 时不做任何改动，保持默认行为。
set -euo pipefail

[ "${WOC_DISABLE_AUDIO:-0}" = "1" ] || exit 0

CONF="${WOC_NGINX_CONF:-/etc/nginx/sites-enabled/default}"
WWW="${WOC_WWW_DIR:-/usr/share/kasmvnc/www}"

[ -f "$CONF" ] || { echo "[04-woc-audio] $CONF 不存在，跳过"; exit 0; }
[ -f "$WWW/index.html" ] || { echo "[04-woc-audio] $WWW/index.html 不存在，跳过"; exit 0; }
grep -q 'WOC_DISABLE_AUDIO' "$CONF" && exit 0

backup="$(mktemp)"
cp "$CONF" "$backup"

perl -0777 -i -pe '
  my $block = "  # WOC_DISABLE_AUDIO\n"
    . "  location = /vnc {\n"
    . "    return 301 /vnc/;\n"
    . "  }\n"
    . "  location /vnc/ {\n"
    . "    alias /usr/share/kasmvnc/www/;\n"
    . "    index index.html;\n"
    . "  }\n"
    . "  location /audio/ {\n"
    . "    return 503;\n"
    . "  }\n\n";
  my $n = s/(^[ \t]*location[ \t]+\/[ \t]*\{)/$block$1/gm;
  die "no location / block found\n" unless $n > 0;
' "$CONF"

if command -v nginx >/dev/null 2>&1 && ! nginx -t >/dev/null 2>&1; then
  echo "[04-woc-audio] nginx -t 校验失败，回滚 $CONF" >&2
  mv "$backup" "$CONF"
  exit 1
fi
rm -f "$backup"
echo "[04-woc-audio] WOC_DISABLE_AUDIO=1: /vnc/ 由 nginx 直出静态文件，/audio/ 返回 503"
