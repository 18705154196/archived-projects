#!/system/bin/sh
# 手动 foreign 阶段：挂载镜像 + debootstrap --foreign（正确 DEBOOTSTRAP_DIR + 清华镜像）
IMG=/data/local/linux.img
MNT=/data/ldroot/rootfs
export PATH=/data/ldroot/assets/bin/arm_64:$PATH
DEBOOT_DIR=/data/ldroot/assets/env/include/bootstrap/debian/debootstrap

mkdir -p "$MNT"
if ! grep -q " $MNT " /proc/mounts; then
  LOOP=$(losetup -f)
  echo "using loop=$LOOP" > /data/local/tmp/foreign.log
  losetup "$LOOP" "$IMG" >> /data/local/tmp/foreign.log 2>&1
  mount -t ext4 "$LOOP" "$MNT" >> /data/local/tmp/foreign.log 2>&1
else
  echo "already mounted" > /data/local/tmp/foreign.log
fi
mount | grep "$MNT" >> /data/local/tmp/foreign.log 2>&1

echo "FOREIGN_START $(date)" >> /data/local/tmp/foreign.log
DEBOOTSTRAP_DIR="$DEBOOT_DIR" bash "$DEBOOT_DIR/debootstrap" --no-check-gpg --foreign --extractor=ar --arch=arm64 --exclude=init,systemd-sysv --include=locales,sudo,man-db bullseye "$MNT" "http://mirrors.tuna.tsinghua.edu.cn/debian/" >> /data/local/tmp/foreign.log 2>&1
echo "FOREIGN_EXIT=$?" >> /data/local/tmp/foreign.log
echo "FOREIGN_DONE $(date)" >> /data/local/tmp/foreign.log
