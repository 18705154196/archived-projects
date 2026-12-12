#!/system/bin/sh
# 手动跑 debootstrap --foreign，全程可见输出，不掩盖错误
cd /data/ldroot/assets/env || exit 1
export PATH=/data/ldroot/assets/bin/arm_64:$PATH
DEBOOTSTRAP_DIR=/data/ldroot/assets/env/include/bootstrap/debian/debootstrap
echo "FOREIGN_START $(date)" > /data/local/tmp/foreign.log
bash "${DEBOOTSTRAP_DIR}/debootstrap" --no-check-gpg --foreign --extractor=ar --arch=arm64 --exclude=init,systemd-sysv --include=locales,sudo,man-db bullseye /data/ldroot/rootfs "http://deb.debian.org/debian/" >> /data/local/tmp/foreign.log 2>&1
echo "FOREIGN_EXIT=$?" >> /data/local/tmp/foreign.log
echo "FOREIGN_DONE $(date)" >> /data/local/tmp/foreign.log
