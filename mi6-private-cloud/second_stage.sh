#!/system/bin/sh
# second-stage：chroot 进 rootfs 完成 debootstrap --second-stage
MNT=/data/ldroot/rootfs
SRC=/data/ldroot/assets/env/include/bootstrap/debian/debootstrap
LOG=/data/local/tmp/second.log

exec > "$LOG" 2>&1
echo "SECOND_START $(date)"

# 1. 复制 debootstrap 主脚本 + functions + pkgdetails 进 rootfs
mkdir -p "$MNT/debootstrap" "$MNT/usr/lib/debootstrap"
cp "$SRC/debootstrap" "$MNT/debootstrap/debootstrap" 2>&1
cp "$SRC/functions" "$MNT/debootstrap/functions" 2>&1
cp "$SRC/pkgdetails" "$MNT/usr/lib/debootstrap/pkgdetails" 2>&1
chmod 755 "$MNT/debootstrap/debootstrap" "$MNT/usr/lib/debootstrap/pkgdetails"
# 去掉第 2 行的外部 arm_64 PATH 注入（second-stage 在 chroot 内应使用 rootfs 自带 PATH）
sed -i 's#^export PATH=/data/ldroot/assets/bin/arm_64:$PATH##' "$MNT/debootstrap/debootstrap"
echo "copied debootstrap + pkgdetails"

# 2. 挂载 proc/sys/dev（second-stage 需要）
mount -t proc proc "$MNT/proc" 2>&1
mount -t sysfs sysfs "$MNT/sys" 2>&1
mount -o bind /dev "$MNT/dev" 2>&1
echo "mounted proc/sys/dev"

# 3. resolv.conf
mkdir -p "$MNT/run"
echo "nameserver 223.5.5.5" > "$MNT/etc/resolv.conf"
echo "nameserver 223.6.6.6" >> "$MNT/etc/resolv.conf"

# 4. chroot 跑 second-stage（用干净的标准 PATH，避免外部 arm_64 路径污染）
echo "running second-stage..."
PATH=/usr/sbin:/usr/bin:/sbin:/bin chroot "$MNT" /debootstrap/debootstrap --second-stage 2>&1
echo "SECOND_STAGE_EXIT=$?"
echo "SECOND_DONE $(date)"
