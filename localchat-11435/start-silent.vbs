' start-silent.vbs —— 启动本地模型服务（静默后台运行），启动成功后弹提示
' 用法：双击本脚本（或桌面「启动本地模型」）。
'   - 服务在后台静默跑，无黑窗口。
'   - 启动成功会弹一个提示框（可关掉，不影响服务）。
'   - 想停：开网页 http://127.0.0.1:11435/ 右上角「停止服务」，或双击「停止本地模型」。

Option Explicit
Dim fso, base, py, logFile, ws, execOut, inUse, line, url

Set fso = CreateObject("Scripting.FileSystemObject")
base = "C:\本地模型区\LocalChat"                          ' LocalChat 目录（硬编码）
py   = base & "\runtime\python.exe"
logFile = base & "\server.log"
url  = "http://127.0.0.1:11435/"
Set ws = CreateObject("WScript.Shell")

' —— 幂等：检测 11435 是否已在监听，已在跑就提示并退出 ——
If PortListening(11435) Then
    MsgBox "本地模型服务已经在运行了。" & vbCrLf & vbCrLf & _
           "聊天界面： " & url & vbCrLf & _
           "停止服务：打开网页右上角「停止服务」，或双击「停止本地模型」。", _
           vbInformation, "本地模型服务"
    WScript.Quit 0
End If

' —— 静默启动 server.py（隐藏窗口、独立进程），日志写 server.log ——
ws.Run """" & py & """ -u """ & base & "\server.py"" --no-ui --log """ & logFile & """", 0, False

' —— 等模型就绪（最多等 60 秒），就绪后弹成功提示 ——
Dim i, ok
ok = False
For i = 1 To 60
    WScript.Sleep 500
    If PortListening(11435) Then
        ok = True
        Exit For
    End If
Next

If ok Then
    MsgBox "本地模型服务已启动成功。" & vbCrLf & vbCrLf & _
           "聊天界面： " & url & vbCrLf & _
           "（这个提示框可以直接关掉，不影响服务）" & vbCrLf & vbCrLf & _
           "停止服务：打开网页右上角「停止服务」，或双击「停止本地模型」。", _
           vbInformation, "本地模型服务"
Else
    MsgBox "服务启动超时，请查看日志：" & vbCrLf & logFile, vbExclamation, "本地模型服务"
End If

' —— 辅助：检测端口是否在监听 ——
Function PortListening(port)
    Dim eo, l
    PortListening = False
    On Error Resume Next
    Set eo = ws.Exec("cmd.exe /c netstat -ano | findstr :" & port & " | findstr LISTENING")
    On Error GoTo 0
    If Not eo Is Nothing Then
        Do While Not eo.StdOut.AtEndOfStream
            l = eo.StdOut.ReadLine
            If InStr(l, "LISTENING") > 0 Then PortListening = True
        Loop
    End If
End Function
