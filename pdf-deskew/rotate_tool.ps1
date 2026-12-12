param([string]$in, [string]$ang, [string]$out)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName Microsoft.VisualBasic
$NODE = 'C:\Users\Administrator\.workbuddy\binaries\node\versions\22.22.2-6\node.exe'
$PDFCLI = 'C:\Users\Administrator\.workbuddy\external-packages\pdf-cli\workbuddy-pdf.exe'
$TOOL = 'D:\pdf-deskew'

# no path arg -> pop up a file picker (avoids cmd Chinese-encoding issues)
if (-not $in) {
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Filter = 'PDF files (*.pdf)|*.pdf|All files (*.*)|*.*'
    $dlg.Title = 'select PDF to rotate'
    if ($dlg.ShowDialog() -eq 'OK') { $in = $dlg.FileName }
    else { Write-Output 'canceled: no file selected'; exit }
}

# no angle arg -> pop up an input box (fully graphical, no black-window typing)
if (-not $ang) {
    $ang = [Microsoft.VisualBasic.Interaction]::InputBox(
        'rotation angle (positive = clockwise, negative = counter-clockwise). e.g. -3.5',
        'rotate angle', '-3.5')
    if ($ang -eq '') { Write-Output 'canceled: no angle'; exit }
}
$a = [double]::Parse($ang)

if (-not $out) {
    $base = [System.IO.Path]::GetFileNameWithoutExtension($in)
    $dir  = [System.IO.Path]::GetDirectoryName($in)
    $safe = $a.ToString().Replace('-', 'm').Replace('.', 'p')
    $out  = Join-Path $dir ($base + '-rot' + $safe + '.pdf')
}

$tmp = Join-Path $env:TEMP 'pdfrot'
if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
New-Item -ItemType Directory -Path $tmp | Out-Null

Copy-Item $in (Join-Path $tmp 'src.pdf')
& "$PDFCLI" (Join-Path $tmp 'src.pdf') (Join-Path $tmp 'pages') -f png --dpi 300 | Out-Null
& "$TOOL\rotate.ps1" -img (Join-Path $tmp 'pages\page-0001.png') -ang $a -out (Join-Path $tmp 'deskewed.png')
& "$NODE" "$TOOL\embed_angle.js" (Join-Path $tmp 'deskewed.png') $out
try { [System.Windows.Forms.MessageBox]::Show('Done:' + $out, 'rotate finished') | Out-Null } catch { }
