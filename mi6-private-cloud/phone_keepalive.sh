#!/system/bin/sh
# ============================================================
#  MI6 私有云 - 防止息屏/休眠导致 EasyTier 掉线
#  用法（adb）：
#    adb push phone_keepalive.sh /data/local/tmp/
#    adb shell su -c 'sh /data/local/tmp/phone_keepalive.sh'
#  建议再挂进 /data/adb/autostart/start.sh，开机自动执行
# ============================================================
set -u

echo "[keepalive] $(date '+%F %T') 开始"

# ---------- 1) WiFi 永不休眠 ----------
# 0 = 永不休眠 / 1 = 仅充电时休眠 / 2 = 永不休眠(旧值兼容)
settings put global wifi_sleep_policy 2
echo "[keepalive] wifi_sleep_policy=$(settings get global wifi_sleep_policy)"

# ---------- 2) 关闭 WiFi 省电模式（最关键）----------
# 省电模式下路由器要等 beacon 周期才转发，实测延迟会从 28ms 飙到 1500ms
if command -v iw >/dev/null 2>&1; then
  for d in wlan0 wlan1; do
    iw dev "$d" set power_save off 2>/dev/null && echo "[keepalive] $d power_save=off"
  done
else
  echo "[keepalive] 主机无 iw，稍后在容器里执行：iw dev wlan0 set power_save off"
fi

# ---------- 3) DNS 别走省电缓存 ----------
settings put global wifi_scan_always_enabled 0 2>/dev/null

# ---------- 4) 可选：持有 wakelock，防 CPU 深度睡眠 ----------
# 会持续耗电/发热（本地天热），默认关闭；如果息屏仍掉线再打开
# echo mi6cloud-easytier > /sys/power/wake_lock 2>/dev/null

# ---------- 5) 确认 EasyTier 在跑 ----------
if pgrep -f easytier-core >/dev/null 2>&1; then
  echo "[keepalive] easytier-core 运行中 PID=$(pgrep -f easytier-core | head -1)"
else
  echo "[keepalive] easytier-core 未运行，尝试启动"
  [ -x /data/adb/modules/easytier_magisk/easytier_core.sh ] && \
    setsid sh /data/adb/modules/easytier_magisk/easytier_core.sh </dev/null >/dev/null 2>&1 &
fi

echo "[keepalive] $(date '+%F %T') 完成"
