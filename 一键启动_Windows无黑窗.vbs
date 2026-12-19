Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = scriptDir
If Not fso.FileExists(scriptDir & "\_win_bootstrap.bat") Then
  shell.Run "cmd /c echo [Error] Missing _win_bootstrap.bat > """ & scriptDir & "\.gui_app.log""", 0, False
  WScript.Quit 1
End If
' 静默调用共用 bootstrap：自动装依赖 + 无黑窗启动，输出写入 .gui_app.log
shell.Run "cmd /c """ & scriptDir & "\_win_bootstrap.bat"" silent", 0, False
