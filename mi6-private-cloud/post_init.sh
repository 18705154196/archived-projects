#!/system/bin/sh
# 容器内初始化：设 root 密码 + 挂载 sdcard + 跑 postinstall
MNT=/data/ldroot/rootfs
LOG=/data/local/tmp/postinstall.log

exec > "$LOG" 2>&1
echo "POST_INIT_START $(date)"

# 1. 确保挂载 proc/sys/dev + sdcard
mount -t proc proc "$MNT/proc" 2>&1
mount -t sysfs sysfs "$MNT/sys" 2>&1
mount -o bind /dev "$MNT/dev" 2>&1
mkdir -p "$MNT/mnt/sdcard"
mount -o bind /sdcard "$MNT/mnt/sdcard" 2>&1
echo "mounted proc/sys/dev/sdcard"

# 2. 设 root 密码 + resolv.conf
echo "nameserver 223.5.5.5" > "$MNT/etc/resolv.conf"
echo "nameserver 223.6.6.6" >> "$MNT/etc/resolv.conf"
echo "mounted resolv.conf"

# 3. 在容器内设 root 密码并跑 postinstall
# 把 postinstall 脚本复制进容器
cp /sdcard/debian_postinstall.sh "$MNT/opt/debian_postinstall.sh" 2>/dev/null
cp /data/local/tmp/debian_postinstall.sh "$MNT/opt/debian_postinstall.sh" 2>/dev/null
chmod +x "$MNT/opt/debian_postinstall.sh"

echo "running postinstall inside chroot..."
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin chroot "$MNT" /bin/bash -c '
echo "root:android" | chpasswd
export DEBIAN_FRONTEND=noninteractive
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
/opt/debian_postinstall.sh
' 2>&1
echo "POST_INIT_EXIT=$?"
echo "POST_INIT_DONE $(date)"
