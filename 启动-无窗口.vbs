' 零窗口启动器：双击后不出现任何控制台黑窗
Option Explicit
Dim fso, sh, base, pyw, q, args
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = "D:\开发环境\Python311\pythonw.exe"
q = Chr(34)
If Not fso.FileExists(pyw) Then
    MsgBox "未找到 pythonw.exe：" & vbCrLf & pyw, 16, "启动失败"
    WScript.Quit 1
End If
sh.CurrentDirectory = base
sh.Environment("PROCESS")("PYTHONUTF8") = "1"
sh.Environment("PROCESS")("PYTHONIOENCODING") = "utf-8"
args = q & pyw & q & " " & q & base & "\main.py" & q
sh.Run args, 0, False
