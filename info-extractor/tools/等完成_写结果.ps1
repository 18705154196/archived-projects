$ErrorActionPreference = 'Continue'
$db  = 'C:\软件安装包\重要信息提取器\发布\重要信息提取器_便携版\data\taskhub.db'
$out = 'C:\软件安装包\重要信息提取器\logs\收尾2_结果.txt'
$py  = 'D:\Tools\Python313\python.exe'

$q = @'
import sqlite3, sys
db = sys.argv[1]
c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
st = c.execute("select state from tasks where id=4").fetchone()[0]
d = dict(c.execute("select state,count(*) from files where task_id=4 group by state").fetchall())
gb = c.execute("select round(sum(size)/1073741824.0,2) from files where task_id=4 and state='placed'").fetchone()[0]
print(st, d.get('placed',0), d.get('skipped',0), d.get('dup_merged',0), d.get('failed',0), d.get('pending',0), gb)
'@

$deadline = (Get-Date).AddMinutes(150)
while ((Get-Date) -lt $deadline) {
    $line = ($q | & $py - $db) -join ' '
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $line" | Out-File -FilePath $out -Append -Encoding utf8
    if ($line -notmatch '^executing') { break }
    Start-Sleep -Seconds 60
}

$final = ($q | & $py - $db) -join ' '
"FINAL $final" | Out-File -FilePath $out -Append -Encoding utf8