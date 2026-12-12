#!/system/bin/sh
# ============================================================
#  Wi-Fi 省电守护  (/data/adb/autostart/wifi_ps_guard.sh, root)
#  作用：持续保证 wlan0 的 power_save = off
#
#  为什么需要它：
#  息屏后 Wi-Fi 进入 PSM 省电，实测 EasyTier 隧道延迟从 ~60ms
#  飙升到 970ms（平均 ~180ms），超过 SMB 超时时间就表现为
#  "共享打不开 / 提示无法连接"。关掉 PSM 后平均降到 62ms。
#
#  power_save 会被系统在 Wi-Fi 重连、飞行模式切换后重置，
#  所以不能只在开机时设一次，必须循环兜底。
# ============================================================

while true; do
  st=$(iw dev wlan0 get power_save 2>/dev/null)
  case "$st" in
    *": on"*)
      iw dev wlan0 set power_save off 2>/dev/null
      echo "[wifi_ps] $(date '+%F %T') power_save 被重置为 on，已重新关闭"
      ;;
  esac
  sleep 30
done
