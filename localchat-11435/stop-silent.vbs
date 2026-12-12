' stop-silent.vbs —— 停止本地模型服务（静默），停止后弹提示
' 用法：双击本脚本（或桌面「停止本地模型」）。
'   - 先请服务优雅退出（/api/shutdown），2 秒后还没退就强杀占用 11435 的进程。

Option Explicit
Dim ws, execOut, line, pid, wasRunning

Set ws = CreateObject("WScript.Shell")
wasRunning = False

' —— 先检测是否在跑 ——
If PortListening(11435) Then
    wasRunning = True

    ' 优雅退出
    On Error Resume Next
    ws.Run "cmd.exe /c curl -s -m 6 -X POST -H ""X-LocalChat: stop"" http://127.0.0.1:11435/api/shutdown >nul 2>&1", 0, True
    On Error GoTo 0

    WScript.Sleep 2000

    ' 兜底强杀
    If PortListening(11435) Then
        On Error Resume Next
        Set execOut = ws.Exec("cmd.exe /c netstat -ano | findstr :11435 | findstr LISTENING")
        On Error GoTo 0
        If Not execOut Is Nothing Then
            Do While Not execOut.StdOut.AtEndOfStream
                line = execOut.StdOut.ReadLine
                pid = ""
                On Error Resume Next
                pid = Trim(Mid(line, InStrRev(line, " ") + 1))
                On Error GoTo 0
                If pid <> "" And IsNumeric(pid) Then
                    ws.Run "cmd.exe /c taskkill /f /pid " & pid & " >nul 2>&1", 0, False
                End If
            Loop
        End If
    End If
End If

If wasRunning Then
    MsgBox "本地模型服务已停止。", vbInformation, "本地模型服务"
Else
    MsgBox "本地模型服务本来就没在运行。", vbInformation, "本地模型服务"
End If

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
