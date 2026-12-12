#!/system/bin/sh
# ============================================================
#  用户自启脚本  (/data/adb/autostart/start.sh, root 运行)
#  手机插电开机 / 重启后，自动把"服务器环境"拉起来：
#   1) 用 Linux Deploy 无头 CLI 启动 Debian 容器（视频方案）
#   2) 容器内启动 Samba(私有云) + ZeroTier(远程接入) 服务
#   3) （可选）软路由 NAT 共享 —— 见文件末尾
#  改完本文件：
#    adb push 本文件 /sdcard/start.sh
#    adb shell su -c 'cp /sdcard/start.sh /data/adb/autostart/start.sh; chmod 755 /data/adb/autostart/start.sh'
#  重启即生效；或手动触发：adb shell su -c '/data/adb/modules/autostart/service.sh'
# ============================================================

echo "[start] $(date '+%F %T') start.sh begin"

# ---------------- 可配置项 ----------------
CONTAINER_NAME="debian"        # Linux Deploy 里建的容器名
ZT_NET_ID=""                   # 你的 ZeroTier 网络 ID（16位十六进制）；留空则不加入
ENV_DIR="/data/ldroot/assets/env"
CLI="$ENV_DIR/cli.sh"
export ENV_DIR

# ---------------- 1) 启动 Linux Deploy 容器 ----------------
if [ ! -x "$CLI" ]; then
  echo "[start] 未找到 cli.sh，跳过容器启动"
else
  echo "[start] 启动容器 $CONTAINER_NAME ..."
  bash "$CLI" -p "$CONTAINER_NAME" start >/dev/null 2>&1 &
  # 等待容器就绪（最多 ~120s）
  for i in $(seq 1 40); do
    if bash "$CLI" -p "$CONTAINER_NAME" shell -u root "true" >/dev/null 2>&1; then
      echo "[start] 容器 $CONTAINER_NAME 已就绪"
      break
    fi
    sleep 3
  done

  # ---------------- 2) 容器内启动 Samba / ZeroTier 服务 ----------------
  bash "$CLI" -p "$CONTAINER_NAME" shell -u root "/opt/start-services.sh" >/dev/null 2>&1 &

  # ---------------- 3) ZeroTier 加入你的虚拟网 ----------------
  if [ -n "$ZT_NET_ID" ]; then
    echo "[start] 容器内 ZeroTier 加入网络 $ZT_NET_ID ..."
    bash "$CLI" -p "$CONTAINER_NAME" shell -u root "zerotier-cli join $ZT_NET_ID" >/dev/null 2>&1 &
  else
    echo "[start] ZT_NET_ID 未配置，跳过 ZeroTier 加入（手动填后重启即可）"
  fi
fi

# ---------------- 4) 软路由 NAT（可选，插 USB 网卡时手动开）----------------
# 用法：把下面两行注释去掉，eth0 为 USB 网卡获得的网口
# echo 1 > /proc/sys/net/ipv4/ip_forward
# iptables -t nat -A POSTROUTING -o wlan0 -j MASQUERADE

echo "[start] $(date '+%F %T') start.sh done"
exit 0
