#!/system/bin/sh
# 修复 MTP：清理残留 f1/f2 链接后重新装配 mtp,adb
LOG=/data/local/tmp/fix_usb.log
exec >> $LOG 2>&1
echo "=== $(date '+%F %T') start ==="
setprop sys.usb.config none
sleep 3
echo "after none: state=$(getprop sys.usb.state) ffs=$(getprop sys.usb.ffs.ready)"
ls -l /config/usb_gadget/g1/configs/b.1/ 2>&1
setprop sys.usb.config mtp,adb
sleep 3
echo "after set: config=$(getprop sys.usb.config) state=$(getprop sys.usb.state) ffs=$(getprop sys.usb.ffs.ready)"
ls -l /config/usb_gadget/g1/configs/b.1/ 2>&1
echo "=== done ==="
