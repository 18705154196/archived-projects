# 小米6（sagit）LineageOS 服务器化 —— 当前状态

> 目标：手机插电即开机、24/7 当 Linux 服务器/软路由（视频方案：LineageOS + Linux Deploy + ZeroTier + 私有云）

## 一、已落地组件

| 组件 | 状态 | 关键路径 / 说明 |
|------|------|------|
| LineageOS 22.2 (Android 15) | ✅ | 前序完成 |
| Magisk 30.7 root | ✅ | `uid=0`，守护进程 `magisk -v` 回 `30.7` |
| 插电自启模块 `autoboot-sw` | ✅ 已装 | `/data/adb/modules/autoboot-sw/system/etc/init/autoboot.rc`；关机插电→充电模式→`setprop sys.powerctl reboot`→回系统。**无需硬件改造**。 |
| AccA (appa app) | ✅ 已装 | 包名 `mattecarra.accapp`，充电控制前端 |
| ACC 模块 (Magisk) | ✅ 已装 | `/data/adb/modules/acc/`；充电上限已设为 **80%**（`acc -s 80`）保养电池 |
| Linux Deploy | ✅ 已装 | 包名 `ru.meefik.linuxdeploy`，视频核心工具 |
| Linux Deploy 无头 CLI 环境 | ✅ | 从 APK 解出到 `/data/ldroot/assets/env`（cli.sh v2.5.1 + 组件 + busybox） |
| Debian 容器配置档案 | ✅ | `/data/ldroot/assets/env/config/debian.conf`：arm64 / bullseye / 文件镜像 `/data/local/linux.img` 6GB / ext4 / 含 `bootstrap extra/ssh` / chroot / 挂载 `/sdcard:/mnt/sdcard` |
| 开机自启脚本 | ✅ | `/data/adb/autostart/start.sh`：重启后用 `cli.sh -p debian start` 拉起容器 + 容器内 `/opt/start-services.sh` |
| 容器内初始化脚本 | ✅ | `/sdcard/debian_postinstall.sh`（容器内即 `/mnt/sdcard/debian_postinstall.sh`）：装 Samba(私有云)+ZeroTier，写 `/opt/start-services.sh` |

## 二、待办（按依赖顺序）

1. **Termux 安装**：经 ghproxy 分块下载到 `/data/local/tmp/Termux.apk`，下完 `adb install`。
2. **验证重启**：确认 autoboot-sw 模块 + ACC 模块正常加载、正常开机、WiFi 自动连。
3. **容器部署**（大文件，网络瓶颈）：
   ```
   export ENV_DIR=/data/ldroot/assets/env
   bash $ENV_DIR/cli.sh -p debian deploy        # 拉 Debian rootfs，约 100–200MB
   ```
4. **容器内初始化**：
   ```
   bash $ENV_DIR/cli.sh -p debian shell -u root /mnt/sdcard/debian_postinstall.sh
   ```
5. **填入 ZeroTier 网络 ID**：编辑 `/data/adb/autostart/start.sh` 的 `ZT_NET_ID`（16 位十六进制），重启即自动加入。

## 三、关键命令速查

```sh
# 手动启停容器
export ENV_DIR=/data/ldroot/assets/env
bash $ENV_DIR/cli.sh -p debian start
bash $ENV_DIR/cli.sh -p debian stop
bash $ENV_DIR/cli.sh -p debian shell -u root "命令"   # 进容器执行

# ACC 充电控制
acc -s 80          # 充到 80% 停
acc -i             # 查看当前配置

# 插电自启模块开关
# 模块在 /data/adb/modules/autoboot-sw；删除该目录即关闭插电自启
```

## 四、注意事项

- **插电自启需你本人实测**：关机状态下插电，看是否自动亮屏进系统（远程无法替你做这个物理动作）。若未触发，模块已留 `on charger` 触发器，必要时可改替换 charger 二进制方案。
- **网络是瓶颈**：手机当前在开放 WiFi（wlan-guest），大文件（>100MB）传输慢且易断。Termux/容器 rootfs 建议连更稳 WiFi 以加速。
- **私有云访问**：容器内 Samba 共享 `\\MI6CLOUD\cloud` 指向 `/mnt/sdcard/cloud`（即手机存储/cloud）。
- **回退**：boot 已备份到 `D:\mi6-lineage\boot_backup_before_autoboot.img`；autoboot-sw 模块删除即恢复普通开机。
