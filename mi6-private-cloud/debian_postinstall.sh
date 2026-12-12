#!/bin/sh
# ============================================================
#  在 Debian 容器内执行的初始化脚本（由 Linux Deploy 无头 CLI 调用）
#  作用：装好 私有云(Samba) + ZeroTier 远程接入，并写好自启服务脚本
#  运行方式：bash cli.sh -p debian shell -u root /opt/debian_postinstall.sh
# ============================================================
set -e
export DEBIAN_FRONTEND=noninteractive
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

echo "[post] apt update ..."
apt-get update

echo "[post] 安装 samba / zerotier-one / 基础工具 ..."
apt-get install -y samba zerotier-one nano curl wget >/dev/null 2>&1 || \
  apt-get install -y samba zerotier-one nano curl wget

# ---------------- 私有云 Samba 共享 ----------------
mkdir -p /mnt/sdcard/cloud
cat > /etc/samba/smb.conf <<'EOF'
[global]
   workgroup = WORKGROUP
   server string = MI6-Cloud
   netbios name = MI6CLOUD
   security = user
   map to guest = bad user
   guest account = nobody

[cloud]
   comment = MI6 Private Cloud
   path = /mnt/sdcard/cloud
   browsable = yes
   read only = no
   guest ok = yes
   create mask = 0775
   directory mask = 0775
EOF

# 给 android 用户设 Samba 密码（与容器登录一致，便于带认证访问）
echo "android:android" | chpasswd
(echo "android"; echo "android") | smbpasswd -a -s android >/dev/null 2>&1 || true

# ---------------- 容器自启服务脚本（被 Android 侧 start.sh 调用）----------------
cat > /opt/start-services.sh <<'EOF'
#!/bin/sh
# 容器内服务自启：Samba(私有云) + ZeroTier(远程接入)
service smbd start 2>/dev/null || smbd -D 2>/dev/null
service nmbd start 2>/dev/null || nmbd -D 2>/dev/null
service zerotier-one start 2>/dev/null || zerotier-one -d 2>/dev/null
exit 0
EOF
chmod +x /opt/start-services.sh

echo "POSTINSTALL_DONE"
