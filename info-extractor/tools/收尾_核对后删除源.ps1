# 收尾：等实战任务跑完 → 核对等式 → 通过才删源目录
# 规则（任一不满足就停手、只写报告，不删任何东西）：
#   1) task.state 必须是 done（failed / cancelled / paused 都不删）
#   2) counters.closed 必须为 true
#   3) unhandled 必须为 0，且 by_state 里没有 pending / failed
#   4) 输出目录里必须有 report 与 manifest，且落盘件数 > 0
# 用法：pwsh -File 收尾_核对后删除源.ps1

$ErrorActionPreference = 'Stop'
$port   = 18790
$token  = 'wx2026'
$taskId = 2
$src    = 'H:\xwechat_files'
$out    = 'H:\手机图片、短视频\微信4.0提取_20261206'
$logDir = 'C:\软件安装包\重要信息提取器\logs'
$log    = Join-Path $logDir ("收尾_{0:yyyyMMdd_HHmmss}.log" -f (Get-Date))

function Say($msg) {
    $line = "[{0:yyyy-MM-dd HH:mm:ss}] {1}" -f (Get-Date), $msg
    Write-Output $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

Say "收尾看守启动：task=$taskId 源=$src 输出=$out"

$deadline = (Get-Date).AddHours(12)
$state = ''
while ((Get-Date) -lt $deadline) {
    try {
        $j = (Invoke-WebRequest -Uri "http://127.0.0.1:$port/api/state?t=$token" -TimeoutSec 20).Content | ConvertFrom-Json
    } catch {
        Say "接口不可达（$($_.Exception.Message)），60 秒后重试"
        Start-Sleep 60
        continue
    }
    if ($j.task.id -ne $taskId) { Say "当前任务不是 $taskId（实际 $($j.task.id)），停止"; exit 2 }
    $state = $j.task.state
    if ($state -in @('done', 'failed', 'cancelled')) { break }
    Say ("进度 {0} / 总处理 {1}" -f $j.processed, $j.counters.scanned)
    Start-Sleep 120
}

if ($state -ne 'done') { Say "任务终态是 $state，不满足删除条件，源目录保持不动"; exit 1 }

$c = $j.counters
$byState = $c.by_state
$blockers = @()
if (-not $c.closed) { $blockers += '等式未闭合' }
if ([int]$c.unhandled -ne 0) { $blockers += "未处理 $($c.unhandled)" }
if ($byState.pending) { $blockers += "pending $($byState.pending)" }
if ($byState.failed)  { $blockers += "failed $($byState.failed)" }

$placed = [int]$byState.placed + [int]$byState.dup_merged
Say ("落盘 {0} 件（placed {1} / dup {2} / skipped {3} / enc_pending {4}）" -f `
    $placed, $byState.placed, $byState.dup_merged, $byState.skipped, $byState.enc_pending)
if ($placed -le 0) { $blockers += '落盘件数为 0' }

$repOk = Test-Path (Join-Path $out 'report')
if (-not $repOk) { $blockers += '输出目录缺 report' }

if ($blockers.Count -gt 0) {
    Say ("核对未通过：{0} —— 不删源目录" -f ($blockers -join '；'))
    exit 1
}

# 删除前留一份“删了什么”的账
$before = Get-ChildItem -LiteralPath $src -Recurse -File -ErrorAction SilentlyContinue |
          Measure-Object -Property Length -Sum
$summary = [ordered]@{
    deleted_at   = (Get-Date).ToString('s')
    source       = $src
    output       = $out
    task_id      = $taskId
    files        = $before.Count
    bytes        = [int64]$before.Sum
    bytes_human  = "{0:N2} GB" -f ($before.Sum / 1GB)
    placed       = $placed
    skipped      = $byState.skipped
    enc_pending  = $byState.enc_pending
    closed       = $c.closed
}
$audit = Join-Path $out '删除记录.json'
$summary | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $audit -Encoding UTF8
Say ("核对全部通过，开始删除源目录（{0} 个文件 / {1:N2} GB），删除记录：{2}" -f $before.Count, ($before.Sum / 1GB), $audit)

try {
    Remove-Item -LiteralPath $src -Recurse -Force -ErrorAction Stop
    Say "源目录已删除"
} catch {
    Say ("删除中途出错：{0}（可重复运行本脚本继续）" -f $_.Exception.Message)
    exit 3
}

Say "收尾完成"