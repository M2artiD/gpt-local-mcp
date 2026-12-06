' run_hidden.vbs —— 零窗口启动器（供计划任务调用，消除 PowerShell 控制台闪窗）
'
' 用法：wscript.exe //nologo run_hidden.vbs tunnel_watch.ps1 [参数...]
'   - wscript.exe 本身是无控制台的 GUI 宿主，配合 WshShell.Run 的窗口样式 0
'     （SW_HIDE），可做到"进程起来但完全不出现窗口"，
'     比 powershell -WindowStyle Hidden 更彻底（后者仍可能闪一下 conhost）。
'   - 脚本路径按本文件所在目录解析，项目整体搬移后无需修改。
Option Explicit
Dim sh, fso, base, cmd, i, args
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
If WScript.Arguments.Count = 0 Then
    WScript.Quit 2
End If
cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File """ _
      & base & "\" & WScript.Arguments(0) & """"
For i = 1 To WScript.Arguments.Count - 1
    cmd = cmd & " " & WScript.Arguments(i)
Next
' 0 = 隐藏窗口；False = 不等待
sh.Run cmd, 0, False
