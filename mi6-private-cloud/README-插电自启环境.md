# 小米6（sagit）刷 LineageOS + 插电自启 · 服务器/软路由 环境说明

> 最后更新：2026-10-29
> 所有刷机包、模块源码、本文档均备份在 `D:\mi6-lineage\`

---

## 一、已完成（软件环境已就绪，并经多次重启验证）

| 项目 | 状态 | 验证方式 |
|---|---|---|
| 整机刷入 LineageOS 22.2（Android 15） | ✅ 稳定 | 开机正常、基带/WiFi/存储全 OK |
| Magisk 30.7 root | ✅ | `adb shell su` 直接返回 `uid=0` |
| **开机自启框架**（Magisk 模块 `autostart`） | ✅ | 重启后自动以 root 执行自启脚本 |
| **无头化：锁屏关闭** | ✅ | `lockscreen.disabled=1`，插电开机无需解锁 |
| **无头化：CPU 唤醒锁** | ✅ | 插电不睡（屏幕仍可按超时熄灭），不会休眠断网 |
| **断电离线自动连 WiFi** | ✅ | 重启后自动连开放网络 `wlan-guest`，~1–2 分钟上线 |
| 重启端到端验证 | ✅ | 开机→进系统(~20s)→自动连网(~80s)→ping 外网 0% 丢包 |

**结论**：除了"插电那一刻自动开机"这件事（必须硬件改造，见第二节），软件侧所有环境已为你准备好。硬件一改完，插电就会自动进入工作状态。

---

## 二、你待做的：硬件改"插电自动开机"

软件无法让手机"插上 USB 供电就开机"——小米6 / LineageOS 没有官方开关，只能改电路。

### 原理
小米6 的电源键是**低电平触发**（PWR_KEY 接到 GND 即开机）。思路：当 USB 的 VBUS（5V）出现时，用三极管/MOSFET 把 PWR_KEY 短暂拉低约 1–2 秒，等效"自动按一下电源键"，从而触发开机。

### 保守方案（推荐先看专帖再动手）
1. 拆机，找到主板上的**电源键焊点 / PWR_KEY 测试点**（这两点短接 = 开机）。
2. 用一只 **NPN 三极管（如 S8050）** + 基极限流电阻（1k–10kΩ）：
   - 基极 ← 经电阻 ← VBUS(USB 5V)
   - 集电极 / 发射极 ← 跨接在 **PWR_KEY 与 GND** 之间
   - 通电瞬间三极管导通，把 PWR_KEY 拉低 → 开机。
3. 行为预期：每次插电都会开机；要关机/断电就拔掉 USB。这正是"插电自启"想要的效果。

### 风险与注意
- 在主板上焊接，需要一定动手能力；务必**完全断电**操作，避免短路烧毁。
- 建议先搜 B站 / 论坛"**小米6 改自动开机 / 充电自动开机**"专帖，对照实物点位再焊。
- **备选（不改硬件）**：少数第三方内核支持 "charge auto boot"，但 LineageOS 官方内核不支持，需另刷内核、风险更高，不推荐。

---

## 三、硬件改完后的验证清单
- 插上 USB 供电（**不按**电源键）→ 应自动开机 → 进 LineageOS → 无需解锁 → 自动连 WiFi → 自启脚本运行。
- 电脑验证：
  ```bash
  adb shell su -c 'cat /data/adb/autostart/autostart.log'
  ```
  应看到 `wakelock acquired` 与 `wlan0 up (时间)`。
- 供电建议：扩展坞/充电器 ≥ 2A；接 USB 网卡、硬盘等外设时电流要更足。

---

## 四、待补：服务器/软路由 App（当前因网络封锁未下载，换正常网络后一键装）

本机与手机所在开放 WiFi 都屏蔽了 F-Droid / GitHub，所以 **Termux / Linux Deploy 的 APK 暂时下不下来**。等你手机连到正常网络（或电脑换网络），用下面命令即可补齐——应用装好后，在 `start.sh` 里取消对应注释就能开机自启：

- **Termux**（跑原生 Linux 工具：sshd / samba / zerotier）
  - F-Droid 搜 `com.termux` 下载 apk → `adb install <Termux.apk>`
- **Linux Deploy**（你 B站那期视频的 Debian 容器方案）
  - F-Droid 搜 `ru.meefik.linuxdeploy` 下载 apk → `adb install <LinuxDeploy.apk>`

> 装好后最简用法：在 Linux Deploy App 里建一个名为 `debian` 的容器（勾 SSH / Samba），再到 `start.sh` 取消 `# /data/data/ru.meefik.linuxdeploy/files/bin/linuxdeploy --start -p "debian"` 这行注释即可。

---

## 五、如何添加你自己的开机自启服务
自启脚本在手机：`/data/adb/autostart/start.sh`（以 root 运行）。

- 直接编辑该文件加入命令保存即可（需用 root 权限写）。
- 或在电脑改好 `D:\mi6-lineage\autostart-module\start.sh` 后推上去：
  ```bash
  adb push D:\mi6-lineage\autostart-module\start.sh /sdcard/start.sh
  adb shell su -c 'cp /sdcard/start.sh /data/adb/autostart/start.sh; chmod 755 /data/adb/autostart/start.sh'
  ```
- 重启即生效；不想重启可手动触发：`adb shell su -c '/data/adb/modules/autostart/service.sh'`

`start.sh` 里已写好三类示例（SMB/ZeroTier/软路由 NAT）的注释模板，按需取消注释。

---

## 六、回退 / 安全
- 停用自启框架（保留文件可恢复）：`adb shell su -c 'rm -rf /data/adb/modules/autostart'`（重启后不再自启）。
- 恢复锁屏：`adb shell su -c 'settings put secure lockscreen.disabled 0'`。
- 所有源码与刷机包备份在 `D:\mi6-lineage\`。

---

## 七、已知小项
- 本机 WiFi 服务冷启动约需 1–2 分钟才就绪，自启脚本会自动等到就绪再连网，无需干预（日志里早期可能的 `Failed transaction` 属正常，已被静默丢弃）。
- 当前连的是开放网络 `wlan-guest`；若要连密码 WiFi，把脚本里 `connect-network wlan-guest open` 的 SSID 与加密类型（`open`→`wpa2`/`wpa3`）改掉即可。
- 若将来刷入官方 firmware 或换 ROM，自启模块与脚本仍适用，只需重新 `adb install` Magisk 并确认 root。
