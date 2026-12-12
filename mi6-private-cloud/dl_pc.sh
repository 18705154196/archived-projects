#!/bin/bash
# PC 侧通过 ghproxy.net 反代下载（本机直连 github 全 502，仅 ghproxy.net 可用）
# Termux 改用 arm64-v8a 专用版（35MB，MI6 骁龙835 匹配），避免 112MB 的 universal 版
set -u
cd /d/mi6-lineage/apps || exit 1

dl() {
  local out="$1" url="$2"
  for i in 1 2 3 4 5; do
    if curl -L --retry 3 --retry-delay 2 -C - -o "$out" --max-time 300 "$url"; then
      echo "OK   $out  ($(stat -c%s "$out" 2>/dev/null || wc -c < "$out") bytes)"
      return 0
    fi
    echo "$out attempt $i failed, retry"
    sleep 2
  done
  echo "FAIL $out"
  return 1
}

dl Termux-arm64.apk "https://ghproxy.net/https://github.com/termux/termux-app/releases/download/v0.118.3/termux-app_v0.118.3%2Bgithub-debug_arm64-v8a.apk"
dl LinuxDeploy.apk "https://ghproxy.net/https://github.com/meefik/linuxdeploy/releases/download/2.6.0/linuxdeploy-2.6.0-259.apk"
dl AccA.apk        "https://ghproxy.net/https://github.com/MatteCarra/AccA/releases/download/v1.0.35/app-release.apk"
dl acc.zip         "https://ghproxy.net/https://github.com/VR-25/acc/releases/download/v2023.10.16/acc_v2023.10.16_202310160.zip"

echo "=== DONE_ALL ==="
ls -l
