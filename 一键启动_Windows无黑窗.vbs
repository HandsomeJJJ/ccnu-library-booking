Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = scriptDir
bootstrap = scriptDir & "\_win_bootstrap.bat"
If Not fso.FileExists(bootstrap) Then
  shell.Run "cmd /c echo [Error] Missing _win_bootstrap.bat > """ & scriptDir & "\.gui_app.log""", 0, False
  WScript.Quit 1
End If
' silent run of shared bootstrap: hidden window, output goes to .gui_app.log
cmd = "cmd /c " & Chr(34) & Chr(34) & bootstrap & Chr(34) & " silent" & Chr(34)
shell.Run cmd, 0, False
