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

# ---------------- 0) USB 默认模式：文件传输(MTP) + 调试 ---------------
# 修复"插 USB 没反应"：默认 USB 只配了 adb，导致不弹文件传输选择框。
# 这里强制默认 MTP+ADB，插线即可传文件（同时保留无线/有线调试）。
#
# ★ 关键：光 setprop 不够。开机时 UsbDeviceManager 常抢先配成 adb-only，
#   把 gadget 的 f1 链接占成 ffs.adb；而 init 的 symlink 命令【不覆盖已存在
#   的链接】，于是 mtp.gs0 永远接不上，state 虽显示 mtp,adb 却没有 MTP 功能。
#   正确做法：先 setprop none（init 会 rm 掉 f1/f2），再设回 mtp,adb。
usb_ensure_mtp() {
  setprop persist.sys.usb.config mtp,adb
  cfg=$(getprop sys.usb.config)
  tgt=$(readlink /config/usb_gadget/g1/configs/b.1/f1 2>/dev/null)
  case "$tgt" in
    *mtp.gs0)
      echo "[start] USB 已是 mtp,adb (f1=mtp.gs0)"
      return 0
      ;;
  esac
  echo "[start] USB 需重装 (cfg=$cfg f1=${tgt:-none})"
  setprop sys.usb.config none
  sleep 2
  setprop sys.usb.config mtp,adb
  sleep 1
  echo "[start] USB 重装后 cfg=$(getprop sys.usb.config) f1=$(readlink /config/usb_gadget/g1/configs/b.1/f1 2>/dev/null)"
}
usb_ensure_mtp
# boot 后期再确认一次（system_server 可能随后覆盖成 adb-only）
setsid sh -c 'sleep 45; setprop persist.sys.usb.config mtp,adb; case "$(readlink /config/usb_gadget/g1/configs/b.1/f1 2>/dev/null)" in *mtp.gs0) ;; *) setprop sys.usb.config none; sleep 2; setprop sys.usb.config mtp,adb ;; esac' </dev/null >/dev/null 2>&1 &

# ---------------- 0.5) ACC 充电控制守护进程兜底启动 ----------------
# 保证 accd 在开机后一定跑起来（正常由 Magisk service 拉起，这里兜底）。
if [ -x /data/adb/modules/acc/service.sh ]; then
  if ! acc -D 2>/dev/null | grep -q "is running"; then
    sh /data/adb/modules/acc/service.sh >/dev/null 2>&1 &
    echo "[start] ACC accd 兜底启动"
  fi
fi

# ---------------- 0.6) EasyTier 虚拟组网兜底启动 ----------------
# 虚拟 IP 10.144.144.1；容器共享 Android 网络命名空间，故 tun0 在容器内也可见，
# Samba 监听 0.0.0.0:445 会直接在虚拟 IP 上可访问。
# 正常由 Magisk 模块 service.sh 拉起，这里兜底（脚本内部有 pgrep 防重复）。
EZT_DIR=/data/adb/modules/easytier_magisk
if [ -x "$EZT_DIR/easytier_core.sh" ]; then
  if ! pgrep -f "$EZT_DIR/easytier-core" >/dev/null 2>&1; then
    setsid sh "$EZT_DIR/easytier_core.sh" </dev/null >/dev/null 2>&1 &
    echo "[start] EasyTier 兜底启动"
  fi
fi

# ---------------- 0.7) Wi-Fi 省电守护（保链路稳定） ----------------
# 息屏后 wlan0 进入 PSM 省电，实测 EasyTier 隧道延迟 60ms → 970ms，
# 超过 SMB 超时就成了"共享打不开"。这里后台常驻，被重置就关回去。
if [ -x /data/adb/autostart/wifi_ps_guard.sh ]; then
  if ! pgrep -f wifi_ps_guard.sh >/dev/null 2>&1; then
    setsid sh /data/adb/autostart/wifi_ps_guard.sh </dev/null >/dev/null 2>&1 &
    echo "[start] Wi-Fi 省电守护已启动"
  fi
fi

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

  # ---------------- 2.5) 绑挂云盘目录（关键，开机即用）----------------
  # 云盘目录已改为 /data/cloud（设备加密区 DE），重启后无需解锁即可用。
  # 这里把它绑到容器的 /mnt/cloud，smbd 才能看到。
  mkdir -p /data/cloud /data/ldroot/rootfs/mnt/cloud
  chmod 777 /data/cloud
  if ! ls /data/ldroot/rootfs/mnt/cloud 2>/dev/null | grep -q . ; then
    mount --bind /data/cloud /data/ldroot/rootfs/mnt/cloud 2>/dev/null \
      && echo "[start] 已绑定 /data/cloud -> 容器 /mnt/cloud"
  fi

  # 2.6) 后台等解锁：① 迁移旧云盘文件  ② 把 /sdcard 绑进容器（附加功能，尽力而为）
  # 注意：迁移直接读主机路径 /storage/emulated/0/cloud，不依赖容器挂载，
  #       因为 Linux Deploy 启动时会用 tmpfs 覆盖容器的 /mnt/sdcard。
  (
    n=0
    while [ $n -lt 180 ]; do
      # 必须"有内容"才算真正解锁；锁屏时 /storage/emulated/0 是空占位目录
      if ls /storage/emulated/0 2>/dev/null | grep -q .; then
        # ① 一次性迁移：旧 /sdcard/cloud -> /data/cloud（cp -an 不覆盖已有文件）
        if [ ! -f /data/cloud/.migrated_from_sdcard ]; then
          if [ -d /storage/emulated/0/cloud ]; then
            cp -an /storage/emulated/0/cloud/. /data/cloud/ 2>/dev/null
            echo "[start] 已迁移旧 /sdcard/cloud -> /data/cloud（$(date '+%F %T')）" >> /data/adb/autostart/autostart.log
          fi
          chmod 777 /data/cloud 2>/dev/null
          touch /data/cloud/.migrated_from_sdcard
        fi
        # ② /sdcard 绑进容器：容器会用 tmpfs 覆盖该挂载点，所以失败就重试几次
        k=0
        while [ $k -lt 6 ]; do
          if [ -d /data/ldroot/rootfs/mnt/sdcard/cloud ]; then
            echo "[start] 已绑定 /sdcard -> 容器 /mnt/sdcard（$(date '+%F %T')）" >> /data/adb/autostart/autostart.log
            break
          fi
          umount /data/ldroot/rootfs/mnt/sdcard 2>/dev/null
          mount --bind /storage/emulated/0 /data/ldroot/rootfs/mnt/sdcard 2>/dev/null
          k=$((k+1)); sleep 8
        done
        exit 0
      fi
      n=$((n+1)); sleep 20
    done
    echo "[start] WARN: 等解锁超时（60 分钟），/sdcard 未绑定；云盘 /data/cloud 不受影响" >> /data/adb/autostart/autostart.log
  ) &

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
