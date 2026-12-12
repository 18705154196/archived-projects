# ============================================================
#  MI6 私有云 - 开机自动开热点
#  - 登录时由 启动文件夹\MI6热点自启.bat 静默调用（无窗口）
#  - 手动时由 启动热点.bat 可见调用（有回显）
#  - 日志：同目录 hotspot_autostart.log
# ============================================================
$ErrorActionPreference = 'Continue'
$log = 'D:\mi6-lineage\tools\hotspot_autostart.log'

function Write-Log([string]$msg) {
    $line = ('{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg)
    try { Add-Content -Path $log -Value $line -Encoding UTF8 } catch { }
    # 静默调用时无控制台，Write-Host 无副作用；手动调用时能看到进度
    try { Write-Host ('  ' + $msg) } catch { }
}

function Get-EthProfile {
    # IanaInterfaceType = 6 是以太网；只用有线做共享源，避免把热点共享给自己
    $all = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]::GetConnectionProfiles()
    foreach ($p in $all) {
        try {
            if ($p.NetworkAdapter.IanaInterfaceType -eq 6) { return $p }
        } catch { }
    }
    return $null
}

function Get-Tm {
    $eth = Get-EthProfile
    if (-not $eth) { return $null }
    return [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]::CreateFromConnectionProfile($eth)
}

Write-Log '==== autostart 开始 ===='

# 1) 等有线网络就绪（开机时网卡可能还没拿到 IP），最多 3 分钟
$tm = $null
for ($i = 0; $i -lt 36; $i++) {
    $tm = Get-Tm
    if ($tm) { break }
    Start-Sleep -Seconds 5
}
if (-not $tm) {
    Write-Log '未检测到以太网连接（等了 3 分钟），本次放弃'
    exit 1
}
Write-Log '以太网就绪'

# 2) 已经开着就不重复操作
if ($tm.TetheringOperationalState.ToString() -eq 'On') {
    Write-Log '热点本来就在运行，跳过'
    exit 0
}

# 3) 启动，失败重试 6 次（开机初期无线网卡偶尔还没就绪）
for ($k = 1; $k -le 6; $k++) {
    try {
        $op = $tm.StartTetheringAsync()
        $n = 0
        while ($op.Status -eq 'Started' -and $n -lt 80) { Start-Sleep -Milliseconds 250; $n++ }
        Start-Sleep -Seconds 2

        if ($tm.TetheringOperationalState.ToString() -eq 'On') {
            $cfg = $tm.GetCurrentAccessPointConfiguration()
            $gw = (Get-NetIPAddress -IPAddress 192.168.137.1 -ErrorAction SilentlyContinue).IPAddress
            Write-Log ('热点已开启  SSID=' + $cfg.Ssid + '  频段=' + $cfg.Band + '  网关=' + $gw)
            exit 0
        }
        Write-Log ('第 ' + $k + ' 次启动未成功，当前状态=' + $tm.TetheringOperationalState)
    }
    catch {
        Write-Log ('第 ' + $k + ' 次启动异常: ' + $_.Exception.Message)
    }
    Start-Sleep -Seconds 10
}

Write-Log '热点启动失败（已重试 6 次），请手动运行 热点管理.cmd 选 1'
exit 1
