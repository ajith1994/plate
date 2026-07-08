' Launches start_server.bat with the console window HIDDEN.
' Put a shortcut to THIS file in the Startup folder (Win+R -> shell:startup)
' to have the Plate server start automatically at Windows login.
' Logs still go to server\logs\server.log.
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
Set shell = CreateObject("WScript.Shell")
shell.Run """" & here & "\start_server.bat""", 0, False
