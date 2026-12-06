Option Explicit
Dim fso, shell, root, project, pythonw, launcher, panel, command
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
project = fso.BuildPath(root, "local_file_mcp")
pythonw = fso.BuildPath(project, ".venv\Scripts\pythonw.exe")
launcher = fso.BuildPath(project, "mcp_silent_launch.py")
panel = fso.BuildPath(project, "tunnel_console.ps1")
command = Chr(34) & pythonw & Chr(34) & " " & Chr(34) & launcher & Chr(34) & " " & Chr(34) & panel & Chr(34)
shell.Run command, 0, False
