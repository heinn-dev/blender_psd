Option Explicit
Dim app, targetPath, doc, docPath, docSaved, isUnsaved
Dim args, fso, scriptDir, alertJsxPath, alertTrigger

Set args = WScript.Arguments
If args.Count = 0 Then WScript.Quit

' doc.FullName always uses backslashes; paths from Blender may not.
targetPath = Replace(args(0), "/", "\")
isUnsaved = "FALSE" ' assume clean/closed

alertTrigger = False
If args.Count > 1 Then
    If UCase(args(1)) = "TRUE" Then alertTrigger = True
End If

On Error Resume Next
    Set app = GetObject(, "Photoshop.Application")
    If Err.Number = 0 Then

        ' First check if the target document is open and unsaved
        For Each doc In app.Documents
            ' doc.FullName throws for a document that has never been saved
            ' (Untitled-1). Under On Error Resume Next, an error inside an If
            ' condition falls *into* the Then branch, so reading it inline
            ' made every untitled document match whatever path was asked
            ' about. Read it on its own line and check Err first.
            Err.Clear
            docPath = ""
            docPath = doc.FullName

            If Err.Number <> 0 Then
                Err.Clear
            ElseIf LCase(Replace(docPath, "/", "\")) = LCase(targetPath) Then
                docSaved = True
                docSaved = doc.Saved

                If Err.Number <> 0 Then
                    Err.Clear
                ElseIf Not docSaved Then
                    isUnsaved = "TRUE"

                    ' Only trigger alert if this specific file is unsaved
                    If alertTrigger Then
                         Set fso = CreateObject("Scripting.FileSystemObject")
                         scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
                         alertJsxPath = fso.BuildPath(scriptDir, "alert.jsx")
                         app.DoJavaScriptFile alertJsxPath
                    End If
                End If
                Exit For
            End If
        Next
    End If
On Error GoTo 0

WScript.StdOut.Write isUnsaved

