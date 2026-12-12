param([string]$img, [double]$ang, [string]$out)
Add-Type -AssemblyName System.Drawing
$ErrorActionPreference = 'Stop'
$src = [System.Drawing.Image]::FromFile($img)
$W = $src.Width
$H = $src.Height
# compute bounding box after rotation so corners are never clipped
$r = $ang * [Math]::PI / 180
$c = [Math]::Cos($r)
$s = [Math]::Sin($r)
$Wp = [Math]::Abs($W * $c) + [Math]::Abs($H * $s)
$Hp = [Math]::Abs($W * $s) + [Math]::Abs($H * $c)
$margin = 6
$cw = [int]($Wp + $margin)
$ch = [int]($Hp + $margin)
$o = New-Object System.Drawing.Bitmap($cw, $ch)
$g = [System.Drawing.Graphics]::FromImage($o)
$g.Clear([System.Drawing.Color]::White)
$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
$g.TranslateTransform($cw/2, $ch/2)
$g.RotateTransform($ang)
$g.TranslateTransform(-$W/2, -$H/2)
$g.DrawImage($src, 0, 0)
$g.Dispose()
$o.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
$src.Dispose()
$o.Dispose()
Write-Output ("rotated " + $ang + " deg -> " + $out)
