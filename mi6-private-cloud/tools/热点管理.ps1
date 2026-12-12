<#
  MI6 私有云 - 第二档：电脑开热点给 MI6 用
  ------------------------------------------------------------------
  电脑只用热点局域网直连 MI6 的 SMB，不加入 EasyTier 虚拟网络，
  因此电脑不会暴露在穿透网络里。

  用法：
    热点管理.ps1              查看状态（谁连上了）
    热点管理.ps1 -Start       开启热点
    热点管理.ps1 -Stop        关闭热点
#>
param(
  [switch]$Start,
  [switch]$Stop
)

$ErrorActionPreference = 'Stop'
$Gateway = '192.168.137.1'

function Title($t) {
  Write-Host ''
  Write-Host ('=' * 58) -ForegroundColor Cyan
  Write-Host ('  ' + $t) -ForegroundColor Cyan
  Write-Host ('=' * 58) -ForegroundColor Cyan
}

function Get-EthProfile {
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
  if (-not $eth) {
    $eth = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]::GetInternetConnectionProfile()
  }
  if (-not $eth) { throw '找不到可上网的以太网连接，请先确认网线。' }
  return [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]::CreateFromConnectionProfile($eth)
}

function Test-Port($ip, $port, $ms) {
  $c = New-Object System.Net.Sockets.TcpClient
  try {
    $a = $c.BeginConnect($ip, $port, $null, $null)
    if ($a.AsyncWaitHandle.WaitOne($ms) -and $c.Connected) {
      $c.EndConnect($a)
      return $true
    }
    return $false
  } catch { return $false }
  finally { try { $c.Close() } catch { } }
}

function Get-Clients {
  $out = @()
  $raw = & arp -a 2>$null
  foreach ($line in $raw) {
    if ($line -match '(192\.168\.137\.\d+)\s+([0-9a-fA-F]{2}(-[0-9a-fA-F]{2}){5})') {
      $ip = $matches[1]
      $mac = $matches[2].ToUpper()
      # 跳过网关、广播地址与组播 MAC，只留真实客户端
      if ($ip -eq $Gateway -or $ip -like '*.255' -or $ip -like '*.0') { continue }
      if ($mac -eq 'FF-FF-FF-FF-FF-FF' -or $mac -eq '00-00-00-00-00-00') { continue }
      $out += [pscustomobject]@{ IP = $ip; MAC = $mac }
    }
  }
  return $out
}

function Show-Status($tm) {
  $state = $tm.TetheringOperationalState.ToString()
  Title '移动热点状态'

  if ($state -ne 'On') {
    Write-Host ('  运行状态 : ' + $state) -ForegroundColor Yellow
    Write-Host ''
    Write-Host '  热点没开。MI6 现在连不上这台电脑。' -ForegroundColor Yellow
    Write-Host '  运行「热点管理.cmd」选 1 即可开启。' -ForegroundColor Yellow
    return
  }

  $cfg = $tm.GetCurrentAccessPointConfiguration()
  Write-Host ('  运行状态 : ' + $state) -ForegroundColor Green
  Write-Host ('  SSID     : ' + $cfg.Ssid)
  Write-Host ('  密码     : ' + $cfg.Passphrase)
  Write-Host ('  频段     : ' + $cfg.Band)
  Write-Host ('  网关     : ' + $Gateway)

  Title '已连接设备'
  $clients = Get-Clients
  if ($clients.Count -eq 0) {
    Write-Host '  暂时没有设备连上。' -ForegroundColor DarkGray
    Write-Host '  请在 MI6 上连接上面这个 Wi-Fi。' -ForegroundColor DarkGray
    return
  }

  $smbHosts = @()
  foreach ($c in $clients) {
    $smb = Test-Port $c.IP 445 400
    $tag = ''
    if ($smb) { $tag = '  << 有 SMB，这就是 MI6'; $smbHosts += $c.IP }
    Write-Host ('  ' + $c.IP.PadRight(16) + $c.MAC + $tag)
  }

  if ($smbHosts.Count -gt 0) {
    Title '访问方式'
    foreach ($ip in $smbHosts) {
      Write-Host ('  资源管理器地址栏输入：  \\' + $ip + '\cloud') -ForegroundColor Green
      Write-Host ('  或先映射网络驱动器：    net use Z: \\' + $ip + '\cloud') -ForegroundColor Green
    }
    Write-Host ''
    Write-Host '  SMB 账号 mi6 / 密码 [密码已脱敏]（也可勾匿名，共享本身开了 guest）' -ForegroundColor DarkGray
  } else {
    Write-Host ''
    Write-Host '  有设备连上，但没探测到 445 共享端口。MI6 的 Samba 可能还没起来。' -ForegroundColor Yellow
  }
}

try {
  $tm = Get-Tm

  if ($Start) {
    Title '开启热点'
    if ($tm.TetheringOperationalState.ToString() -eq 'On') {
      Write-Host '  热点本来就在开着。' -ForegroundColor Green
    } else {
      Write-Host '  正在启动...' -ForegroundColor DarkGray
      $op = $tm.StartTetheringAsync()
      $i = 0
      while ($op.Status -eq 'Started' -and $i -lt 80) { Start-Sleep -Milliseconds 250; $i++ }
      Start-Sleep -Seconds 1
      if ($tm.TetheringOperationalState.ToString() -eq 'On') {
        Write-Host '  已开启。' -ForegroundColor Green
      } else {
        Write-Host '  启动失败，状态仍是：' -NoNewline; Write-Host $tm.TetheringOperationalState -ForegroundColor Red
        Write-Host '  可能是无线网卡被占用，试试先断开所有 Wi-Fi 连接再重试。' -ForegroundColor Yellow
      }
    }
    Show-Status $tm
    exit 0
  }

  if ($Stop) {
    Title '关闭热点'
    if ($tm.TetheringOperationalState.ToString() -eq 'Off') {
      Write-Host '  热点本来就没开。' -ForegroundColor DarkGray
    } else {
      $op = $tm.StopTetheringAsync()
      $i = 0
      while ($op.Status -eq 'Started' -and $i -lt 80) { Start-Sleep -Milliseconds 250; $i++ }
      Start-Sleep -Seconds 1
      Write-Host ('  当前状态：' + $tm.TetheringOperationalState) -ForegroundColor Green
    }
    Write-Host ''
    Write-Host '  提示：关掉热点后 MI6 会失去网络，EasyTier 也会断。' -ForegroundColor Yellow
    exit 0
  }

  Show-Status $tm
  exit 0
}
catch {
  Write-Host ''
  Write-Host ('  出错：' + $_.Exception.Message) -ForegroundColor Red
  exit 1
}
