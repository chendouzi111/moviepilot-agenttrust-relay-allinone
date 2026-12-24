#!/usr/bin/env bash
# 将宿主机的全局 IPv6 写入 MoviePilot 配置目录，供全能版插件读取并同步 DDNS。
set -euo pipefail
OUT="${1:-/vol1/1000/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt}"
IFACE="${2:-}"
if [ -z "$IFACE" ]; then
  IFACE="$(ip -6 route show default 2>/dev/null | awk '{print $5; exit}')"
fi
if [ -z "$IFACE" ]; then
  exit 0
fi
ADDR="$(ip -6 -o addr show dev "$IFACE" scope global 2>/dev/null | awk '$4 !~ /^(fe80|::)/ && $0 !~ /temporary|deprecated/ {split($4,a,"/"); print a[1]; exit}')"
if [ -z "$ADDR" ]; then
  exit 0
fi
TMP="${OUT}.tmp.$$"
printf '%s\n' "$ADDR" > "$TMP"
mv -f "$TMP" "$OUT"
