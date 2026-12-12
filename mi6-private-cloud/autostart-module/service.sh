#!/system/bin/sh
# ============================================================
#  Magisk 模块开机自启调度器  ——  头无服务器 / 软路由 / 私有云
#  本脚本在每次开机时由 Magisk 以 root 身份自动执行。
#  职责：保持唤醒 + 确保联网 + 派发用户自启脚本。
# ============================================================
MODDIR=${0%/*}
ASD=/data/adb/autostart
LOG=$ASD/autostart.log
mkdir -p "$ASD"

echo "" >> "$LOG"
echo "[autostart] $(date '+%F %T') boot-service start (uid=$(id -u))" >> "$LOG"

# 1) 保持 CPU 唤醒（屏幕仍可按超时熄灭）—— 头无服务器关键，避免休眠断网
if echo "autostart_cpu" > /sys/power/wake_lock 2>/dev/null; then
  echo "[autostart] wakelock acquired (cpu stays awake, screen may dim)" >> "$LOG"
else
  echo "[autostart] WARN: wakelock failed (device may sleep)" >> "$LOG"
fi

# 2) 确保联网：本机 WiFi 服务冷启动约需 2-3 分钟，静等就绪后一次性强制连接
#    （LineageOS 不会主动 autojoin 此开放网络，必须显式连；否则无头断网）
ensure_net() {
  # 关掉 captive portal 误判，避免开放网络被当成"无网"而弃用
  settings put global captive_portal_detection_enabled 0 2>/dev/null
  # 本机 WiFi 服务冷启动极慢（需数分钟才就绪），故先等 60s 再复位一次，之后后台持续重试连网。
  sleep 60
  su 2000 -c 'svc wifi disable' 2>/dev/null; sleep 3
  su 2000 -c 'svc wifi enable' 2>/dev/null; sleep 5
  local t=0
  while [ $t -lt 120 ]; do
    if ip addr show wlan0 2>/dev/null | grep -q "inet "; then
      echo "[autostart] wlan0 up ($(date '+%F %T'))" >> "$LOG"
      return 0
    fi
    # 服务未就绪时 connect 会 Failed transaction，属正常早期现象，丢弃噪声
    su 2000 -c 'cmd wifi connect-network wlan-guest open' >/dev/null 2>&1
    sleep 10; t=$((t+1))
  done
  echo "[autostart] WARN: wlan0 still down after ~$((60 + 120*10))s" >> "$LOG"
}
ensure_net &

# 3) 派发用户自启脚本（你真正要跑的服务写在这里）
USER_SCRIPT=$ASD/start.sh
if [ -x "$USER_SCRIPT" ]; then
  echo "[autostart] dispatch $USER_SCRIPT" >> "$LOG"
  "$USER_SCRIPT" >> "$LOG" 2>&1 &
else
  echo "[autostart] $USER_SCRIPT missing or not executable" >> "$LOG"
fi

echo "[autostart] dispatched, net settling in background" >> "$LOG"
