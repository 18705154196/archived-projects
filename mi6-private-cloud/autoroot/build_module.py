import zipfile, os

src = 'D:/mi6-lineage'
module_dir = os.path.join(src, 'autoroot')
out = os.path.join(src, 'autoroot.zip')

with open(os.path.join(module_dir, 'module.prop'), 'r', encoding='utf-8') as f:
    module_prop = f.read()
with open(os.path.join(module_dir, 'service.sh'), 'r', encoding='utf-8') as f:
    service_sh = f.read()

# 自包含 update-binary：不依赖 magisk util_functions / unzip，直接把模块文件写进 /data/adb/modules/autoroot
updater = (
    "#!/sbin/sh\n"
    "ui_print() { echo \"$1\"; }\n"
    "OUTFD=$2\n"
    "ZIPFILE=$3\n"
    "MODDIR=/data/adb/modules/autoroot\n"
    "ui_print \"AutoRoot: mounting /data\"\n"
    "mount -o rw /data 2>/dev/null || mount /data 2>/dev/null\n"
    "mkdir -p \"$MODDIR\"\n"
    "cd \"$MODDIR\" || exit 1\n"
    "cat > module.prop <<'PROP_EOF'\n"
    + module_prop +
    "PROP_EOF\n"
    "cat > service.sh <<'SERVICE_EOF'\n"
    + service_sh +
    "SERVICE_EOF\n"
    "chmod 644 module.prop\n"
    "chmod 755 service.sh\n"
    "ui_print \"AutoRoot: installed to $MODDIR\"\n"
    "ui_print \"Reboot to activate.\"\n"
    "exit 0\n"
)

def add(z, arcname, content, mode=0o644):
    zi = zipfile.ZipInfo(arcname)
    zi.external_attr = mode << 16
    zi.compress_type = zipfile.ZIP_DEFLATED
    z.writestr(zi, content)

with zipfile.ZipFile(out, 'w') as z:
    add(z, 'module.prop', module_prop)
    add(z, 'service.sh', service_sh, 0o755)
    add(z, 'META-INF/com/google/android/update-binary', updater, 0o755)
    add(z, 'META-INF/com/google/android/updater-script', '#MAGISK\n')

print('built', out, os.path.getsize(out), 'bytes')
