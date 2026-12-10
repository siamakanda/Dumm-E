' Console-less launcher for the Dumm-E scheduled worker.
' Task Scheduler points at this file (via wscript.exe) instead of run.bat, because an
' interactive-logon task that runs a .bat flashes a cmd.exe window on every tick.
Option Explicit
Dim shell, fso, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
command = """" & fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "run.bat") & """ --run-scheduled"
shell.Run command, 0, False
