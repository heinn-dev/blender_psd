Option Explicit

' Ask an already-running Photoshop to open the synced PSD.
'
' Uses the COM DOM directly rather than DoJavaScriptFile, so it does not go
' through the scripting engine and never trips Photoshop's "a script is trying
' to..." warning.
'
' GetObject (not CreateObject) means this is a no-op when Photoshop is closed -
' launching Photoshop uninvited would be far too intrusive for a sync button.
'
' args(0) = absolute path to the .psd
' stdout  = OPENED | ALREADY_OPEN | NO_PHOTOSHOP | FAILED

Dim app, args, targetPath, doc, docPath, found, status

Set args = WScript.Arguments
If args.Count = 0 Then
    WScript.Quit
End If

' doc.FullName always uses backslashes, but paths coming from Blender can carry
' forward slashes. Without normalising, an already-open document is missed and
' we fall through to app.Open - harmless (Photoshop just activates it) but the
' reported status would be wrong.
targetPath = Replace(args(0), "/", "\")
found = False
status = "NO_PHOTOSHOP"

On Error Resume Next
    Set app = GetObject(, "Photoshop.Application")

    If Err.Number = 0 Then
        status = "FAILED"

        For Each doc In app.Documents
            ' doc.FullName throws for a never-saved document (Untitled-1), and
            ' under On Error Resume Next an error inside an If condition falls
            ' *into* the Then branch. Inline, that made an untitled document
            ' "match": it got activated, ALREADY_OPEN was reported, and the PSD
            ' was never opened - so Direct Layer Sync then failed with not_open.
            Err.Clear
            docPath = ""
            docPath = doc.FullName

            If Err.Number <> 0 Then
                Err.Clear
            ElseIf LCase(Replace(docPath, "/", "\")) = LCase(targetPath) Then
                found = True
                Exit For
            End If
        Next

        If found Then
            ' Already open: bring it forward rather than opening a second copy.
            Set app.ActiveDocument = doc
            If Err.Number = 0 Then
                status = "ALREADY_OPEN"
            Else
                Err.Clear
                status = "ALREADY_OPEN"
            End If
        Else
            app.Open targetPath
            If Err.Number = 0 Then
                status = "OPENED"
            Else
                Err.Clear
                status = "FAILED"
            End If
        End If
    End If
On Error GoTo 0

' Blender launches this with wscript and does not wait, so that opening a large
' document cannot freeze the UI. wscript has no stdout, so the status write is
' best-effort - it exists for running this under cscript when debugging.
On Error Resume Next
    WScript.StdOut.Write status
On Error GoTo 0
