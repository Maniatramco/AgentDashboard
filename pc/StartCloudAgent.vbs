' Used at logon (Startup folder): links this PC to the cloud copy of the Workshop dashboard. No window.
Set sh = CreateObject("WScript.Shell")
dir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
sh.Run """C:\Users\Laya\AppData\Local\Programs\Python\Python312\pythonw.exe"" """ & dir & "\dashboard\pc_agent.py""", 0, False
