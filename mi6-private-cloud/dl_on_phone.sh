#!/system/bin/sh
# 在手机侧直接下载 APK / 模块（手机可直连 GitHub CDN），再本地安装
set -x
cd /data/local/tmp
echo "=== downloading APKs (phone-side, bypass PC proxy) ==="
curl -L --retry 6 --retry-delay 3 --max-time 280 -o Termux.apk "https://github.com/termux/termux-app/releases/download/v0.118.3/termux-app_v0.118.3%2Bgithub-debug_universal.apk"
curl -L --retry 6 --retry-delay 3 --max-time 200 -o LinuxDeploy.apk "https://github.com/meefik/linuxdeploy/releases/download/2.6.0/linuxdeploy-2.6.0-259.apk"
curl -L --retry 6 --retry-delay 3 --max-time 200 -o AccA.apk "https://github.com/MatteCarra/AccA/releases/download/v1.0.35/app-release.apk"
curl -L --retry 6 --retry-delay 3 --max-time 200 -o acc.zip "https://github.com/VR-25/acc/releases/download/v2023.10.16/acc_v2023.10.16_202310160.zip"
echo "=== sizes ==="
ls -l Termux.apk LinuxDeploy.apk AccA.apk acc.zip
echo "=== installing APKs ==="
pm install -r /data/local/tmp/Termux.apk
pm install -r /data/local/tmp/LinuxDeploy.apk
pm install -r /data/local/tmp/AccA.apk
echo "=== staging acc module zip ==="
cp acc.zip /sdcard/acc.zip
echo DONE_DOWNLOAD
