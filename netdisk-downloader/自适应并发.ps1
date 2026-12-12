<#
  自适应并发守护进程
  ------------------------------------------------------------------
  作用：按本机实时负载（CPU / 可用内存 / 磁盘队列）自动升降 aria2 并发，
        资源充裕时拉满 16 连接快速下完，资源吃紧时自动降档避免把电脑拖死。

  原理：aria2 的 RPC 接口 aria2.changeOption 支持对「正在下载」的任务
        实时修改 split / max-connection-per-server，改完立即生效，
        不暂停、不断点、不重下（已实测确认）。

  由 启动器.bat 以隐藏窗口拉起，停止.bat 会一并结束。
  不想要自适应：删掉本文件即可，aria2 会退回 aria2.conf 里的固定值。
#>
param([switch]$AdaptiveGuard, [int]$Once = 0, [string]$Simulate = '')

$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'

$Root   = $PSScriptRoot
if ([string]::IsNullOrEmpty($Root)) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
if ([string]::IsNullOrEmpty($Root)) { $Root = (Get-Location).Path }
$Log    = Join-Path $Root '自适应日志.txt'
$Conf   = Join-Path $Root 'aria2\aria2.conf'
$Port   = 6800
$Secret = ''

# ---------- 读取 aria2.conf 里的端口与密钥，避免用户改过之后失联 ----------
if (Test-Path -LiteralPath $Conf) {
    foreach ($line in (Get-Content -LiteralPath $Conf -Encoding UTF8)) {
        if ($line -match '^\s*rpc-listen-port\s*=\s*(\d+)') { $Port = [int]$Matches[1] }
        if ($line -match '^\s*rpc_密钥字段\s*=\s*(\S+)')     { $Secret = $Matches[1] }
    }
}

# ---------- 档位表：压力越大，连接数与同时在下的任务数越小 ----------
$script:Levels = @(
    [pscustomobject]@{ Name = '极速';   Split = 16; Tasks = 8; Ceil = 0.50 },
    [pscustomobject]@{ Name = '标准';   Split = 12; Tasks = 5; Ceil = 0.66 },
    [pscustomobject]@{ Name = '均衡';   Split = 8;  Tasks = 4; Ceil = 0.78 },
    [pscustomobject]@{ Name = '省资源'; Split = 4;  Tasks = 2; Ceil = 0.87 },
    [pscustomobject]@{ Name = '极简';   Split = 2;  Tasks = 1; Ceil = 9.99 }
)

function Write-Log([string]$Text) {
    if ([string]::IsNullOrEmpty($Log)) { return }
    try {
        $line = ("[{0}] {1}" -f (Get-Date -Format 'MM-dd HH:mm:ss'), $Text) + "`r`n"
        [System.IO.File]::AppendAllText($Log, $line, (New-Object System.Text.UTF8Encoding $false))
    } catch { }
}

function Rotate-Log {
    try {
        if ((Get-Item -LiteralPath $Log -Force).Length -gt 512KB) {
            Move-Item -LiteralPath $Log -Destination ($Log + '.bak') -Force
        }
    } catch { }
}

function Invoke-Rpc {
    param([string]$Method, [object[]]$Params = @())
    $p = New-Object System.Collections.ArrayList
    if ($Secret) { [void]$p.Add("token:$Secret") }
    foreach ($x in $Params) { [void]$p.Add($x) }
    $body = @{
        jsonrpc = '2.0'
        id      = 'adaptive'
        method  = $Method
        params  = @($p.ToArray())
    } | ConvertTo-Json -Depth 10 -Compress
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/jsonrpc" -Method Post -Body $body `
                               -ContentType 'application/json' -TimeoutSec 4 -UseBasicParsing
        if ($null -eq $r) { return $null }
        if ($r.error) { return $null }
        return $r.result
    } catch { return $null }
}

# ---------- 性能计数器：单次读取仅 1~2ms；不可用时回落到 CIM ----------
function New-Counter {
    param([string]$Category, [string]$Counter, [string]$Instance)
    try {
        if ($Instance) { $c = New-Object System.Diagnostics.PerformanceCounter($Category, $Counter, $Instance) }
        else           { $c = New-Object System.Diagnostics.PerformanceCounter($Category, $Counter) }
        $null = $c.NextValue()      # 第一次总是 0，用来打点
        return $c
    } catch { return $null }
}

$script:CCpu = New-Counter 'Processor'    '% Processor Time'         '_Total'
$script:CMem = New-Counter 'Memory'       'Available MBytes'         ''
$script:CDq  = New-Counter 'PhysicalDisk' 'Avg. Disk Queue Length'   '_Total'
$script:CDt  = New-Counter 'PhysicalDisk' '% Disk Time'              '_Total'

# 物理内存总量只查一次（CIM 首次查询较慢，不值得每轮都查）
$script:TotalMB = 0
try {
    $os = Get-CimInstance Win32_OperatingSystem
    $script:TotalMB = [double]$os.TotalVisibleMemorySize / 1024.0
    $null = $os
} catch { }
if ($script:TotalMB -le 0) { $script:TotalMB = 8192 }

# -Simulate "5,5,90,90,..." 回放指定 CPU 百分比序列，仅用于自检
$script:SimQueue = @()
if ($Simulate) {
    $script:SimQueue = @($Simulate -split ',' | Where-Object { $_ -ne '' } | ForEach-Object { [double]$_ })
}

function Read-Sample {
    # -Simulate 模式：按给定序列回放假负载，用于验证档位决策（不影响真实采样）
    if ($script:SimQueue.Count -gt 0) {
        $v = [double]$script:SimQueue[0]
        $script:SimQueue = @($script:SimQueue | Select-Object -Skip 1)
        return [pscustomobject]@{ Cpu = $v; Avail = $script:TotalMB * 0.6; DiskQ = 0.05; DiskT = 1.0 }
    }

    $r = [pscustomobject]@{ Cpu = $null; Avail = $null; DiskQ = $null; DiskT = $null }

    if ($script:CCpu) { try { $r.Cpu   = [double]$script:CCpu.NextValue() } catch { $script:CCpu = $null } }
    if ($script:CMem) { try { $r.Avail = [double]$script:CMem.NextValue() } catch { $script:CMem = $null } }
    if ($script:CDq)  { try { $r.DiskQ = [double]$script:CDq.NextValue() }  catch { $script:CDq  = $null } }
    if ($script:CDt)  { try { $r.DiskT = [double]$script:CDt.NextValue() }  catch { $script:CDt  = $null } }

    # 回落：计数器坏了也不至于瞎跑
    if ($null -eq $r.Cpu) {
        try { $r.Cpu = [double](Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'").PercentProcessorTime } catch { }
    }
    if ($null -eq $r.Avail) {
        try { $r.Avail = [double](Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024.0 } catch { }
    }
    if ($null -eq $r.DiskQ) {
        try { $r.DiskQ = [double](Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'").AvgDiskQueueLength } catch { }
    }
    return $r
}

function Get-Pressure($s) {
    $cpuP = 0.0
    if ($null -ne $s.Cpu) { $cpuP = [Math]::Min(1.0, [Math]::Max(0.0, $s.Cpu / 100.0)) }

    $memP = 0.0
    if ($null -ne $s.Avail -and $script:TotalMB -gt 0) {
        $ratio = $s.Avail / $script:TotalMB
        if ($ratio -lt 0.20) { $memP = [Math]::Min(1.0, (0.20 - $ratio) / 0.15) }
    }

    $diskP = 0.0
    if ($null -ne $s.DiskQ) {
        $diskP = [Math]::Min(1.0, [Math]::Max(0.0, $s.DiskQ / 4.0))
    } elseif ($null -ne $s.DiskT) {
        $diskP = [Math]::Min(1.0, [Math]::Max(0.0, $s.DiskT / 100.0)) * 0.8
    }

    return [pscustomobject]@{
        P    = [Math]::Max($cpuP, [Math]::Max($memP, $diskP))
        Cpu  = $cpuP
        Mem  = $memP
        Disk = $diskP
    }
}

function Get-LevelIndex([double]$p) {
    for ($i = 0; $i -lt $script:Levels.Count; $i++) {
        if ($p -lt $script:Levels[$i].Ceil) { return $i }
    }
    return $script:Levels.Count - 1
}

function Apply-Level([int]$idx) {
    $lv = $script:Levels[$idx]
    $ok = $false

    # ★ 参数形状有坑：PowerShell 绑定 [object[]] 参数时会先把数组展平一层。
    #   因此「N 个平铺参数」写成 @(a,b) 正好；「一个本身是数组的参数」必须写成
    #   (,@(a,b)) 才不会被吃掉一层。写错时 JSON 形状不对，aria2 回 400，错误又被
    #   SilentlyContinue 吞掉 —— 表现为"档位在变、连接数不变"的静默失败。
    if ($null -ne (Invoke-Rpc -Method 'aria2.changeGlobalOption' -Params @(@{ 'max-concurrent-downloads' = "$($lv.Tasks)" }))) { $ok = $true }

    # tellActive 的参数是 [keys]（键名数组），属于"数组里套数组"，要一元逗号
    $active = Invoke-Rpc -Method 'aria2.tellActive' -Params (,@('gid', 'completedLength', 'totalLength'))
    if ($null -eq $active) { return $ok }

    $list = @($active)
    foreach ($t in $list) {
        # changeOption 的参数是 [gid, options] 两个平铺参数，用 @(...) 即可
        [void](Invoke-Rpc -Method 'aria2.changeOption' -Params @(
                $t.gid,
                @{ 'split' = "$($lv.Split)"; 'max-connection-per-server' = "$($lv.Split)" }
            ))
    }

    # 只有在「省资源 / 极简」这两档、且同时下太多任务时，才暂停进度最少的那些
    if ($idx -ge 3 -and $list.Count -gt $lv.Tasks) {
        $ranked = $list | Sort-Object {
            $tot = [double]$_.totalLength
            if ($tot -le 0) { $tot = 1 }
            [double]$_.completedLength / $tot
        } -Descending
        $keep = @($ranked | Select-Object -First $lv.Tasks | ForEach-Object { $_.gid })
        foreach ($t in $list) {
            if ($keep -notcontains $t.gid) {
                [void](Invoke-Rpc -Method 'aria2.pause' -Params @($t.gid))
                Write-Log "  任务 $($t.gid) 已暂停（并发超限，稍后可手动恢复）"
            }
        }
    }
    return $true
}

function Format-State($pr, $s) {
    $memTxt = if ($null -ne $s.Avail) { '{0:N0}MB' -f $s.Avail } else { 'n/a' }
    $dqTxt  = if ($null -ne $s.DiskQ) { '{0:N2}' -f $s.DiskQ } else { 'n/a' }
    $cpuTxt = if ($null -ne $s.Cpu) { '{0:N0}%' -f $s.Cpu } else { 'n/a' }
    return "压力 {0:N2} | CPU {1} | 可用内存 {2} | 磁盘队列 {3}" -f $pr.P, $cpuTxt, $memTxt, $dqTxt
}

# ================= 主循环 =================
# 写 PID 文件，启动器据此判断守护是否已在运行（避免重复拉起）；-Once 自检模式不写
$PidFile = Join-Path $Root '自适应.pid'
if ($Once -eq 0) { try { [System.IO.File]::WriteAllText($PidFile, "$PID", (New-Object System.Text.ASCIIEncoding)) } catch { } }

Write-Log "==== 自适应守护启动 | RPC 127.0.0.1:$Port | 初始档位 $($script:Levels[0].Name)（$($script:Levels[0].Split) 连接）===="

$smooth      = $null
$cur         = 0
$upStreak    = 0
$lastChange  = Get-Date
$iter        = 0
$offline     = 0
$warned      = $false

# 预热：让 CPU 计数器拿到有效间隔，同时按当时的真实负载决定起始档位
Start-Sleep -Seconds 4
$warm = Read-Sample
$warmPr = Get-Pressure $warm
$smooth = $warmPr.P
$cur = Get-LevelIndex $smooth
[void](Apply-Level $cur)
Write-Log ("预热后起始档位 -> {0}（{1} 连接 / {2} 任务）| {3}" -f `
        $script:Levels[$cur].Name, $script:Levels[$cur].Split, $script:Levels[$cur].Tasks, (Format-State $warmPr $warm))
if ($Once -gt 0) {
    Write-Host ("  预热  档位={0} 连接={1}/{2}任务  压力={3:N3}  CPU={4:N1}%  内存可用={5:N0}MB  磁盘队列={6:N2}" -f `
            $script:Levels[$cur].Name, $script:Levels[$cur].Split, $script:Levels[$cur].Tasks, `
            $warmPr.P, $warm.Cpu, $warm.Avail, $warm.DiskQ)
}

while ($true) {
    Start-Sleep -Seconds 3
    $iter++

    # 引擎没起来就等着，连续 20 分钟等不到则自行退出，不留僵尸进程
    if ($null -eq (Invoke-Rpc -Method 'aria2.getVersion' -Params @())) {
        $offline++
        if (-not $warned) { Write-Log '  aria2 引擎暂未响应，等待中…'; $warned = $true }
        if ($offline -ge 400) { Write-Log '  长时间等不到 aria2，守护进程退出。'; break }
        continue
    }
    $offline = 0
    $warned  = $false
    $s  = Read-Sample
    $pr = Get-Pressure $s

    # 指数平滑：避免某一两个采样尖峰就把并发打下来又弹回去
    if ($null -eq $smooth) { $smooth = $pr.P } else { $smooth = 0.55 * $smooth + 0.45 * $pr.P }

    $target = Get-LevelIndex $smooth
    $since  = ((Get-Date) - $lastChange).TotalSeconds

    if ($target -gt $cur) {
        # ---- 降档：立刻执行，卡了就要马上救 ----
        if ($since -ge 3) {
            $cur = $target
            [void](Apply-Level $cur)
            $lastChange = Get-Date
            $upStreak = 0
            $lv = $script:Levels[$cur]
            Write-Log ("降档 -> {0}（{1} 连接 / 最多 {2} 个任务）| {3}" -f $lv.Name, $lv.Split, $lv.Tasks, (Format-State $pr $s))
        }
    }
    elseif ($target -lt $cur) {
        # ---- 升档：必须连续 3 次（约 9 秒）都判定可以升，才真的升 ----
        $upStreak++
        if ($upStreak -ge 3 -and $since -ge 9) {
            $cur = $target
            [void](Apply-Level $cur)
            $lastChange = Get-Date
            $upStreak = 0
            $lv = $script:Levels[$cur]
            Write-Log ("升档 -> {0}（{1} 连接 / 最多 {2} 个任务）| {3}" -f $lv.Name, $lv.Split, $lv.Tasks, (Format-State $pr $s))
        }
    }
    else {
        $upStreak = 0
    }

    # 每 5 分钟留一条心跳，方便事后回看当时的负载曲线
    if ($iter % 100 -eq 0) {
        $lv = $script:Levels[$cur]
        Write-Log ("心跳 | 当前 {0}（{1} 连接）| {2}" -f $lv.Name, $lv.Split, (Format-State $pr $s))
        Rotate-Log
    }

    # -Once 自检模式：每轮把判定结果打到控制台，跑够指定轮数就退出
    if ($Once -gt 0) {
        $lv = $script:Levels[$cur]
        Write-Host ("  第{0}轮  档位={1} 连接={2}/{3}任务  压力={4:N3}  CPU={5:N1}%  内存可用={6:N0}MB  磁盘队列={7:N2}" -f `
                $iter, $lv.Name, $lv.Split, $lv.Tasks, $pr.P, $s.Cpu, $s.Avail, $s.DiskQ)
        if ($iter -ge $Once) { break }
    }
}

Write-Log '==== 守护进程已退出 ===='
try { Remove-Item -LiteralPath $PidFile -Force } catch { }
