Unicode True
RequestExecutionLevel user
SilentInstall silent
AutoCloseWindow true
!include "LogicLib.nsh"
Name "Conduit"
OutFile "..\dist\ConduitLauncher.exe"
Icon "..\app\assets\app_icon.ico"
VIProductVersion "7.3.5.0"
VIAddVersionKey "ProductName" "Conduit"
VIAddVersionKey "FileDescription" "Conduit launcher"
VIAddVersionKey "FileVersion" "7.3.5.0"
VIAddVersionKey "LegalCopyright" "Conduit contributors; GPL-3.0-only"

Section
  ; If Conduit is already running (for example hidden in background mode),
  ; signal it to unhide and focus instead of asking Task Scheduler to ignore a second launch.
  System::Call 'kernel32::OpenEventW(i 0x0002, i 0, w "Local\ConduitShowWindow") p .r3'
  ${If} $3 != 0
    System::Call 'kernel32::SetEvent(p r3)'
    System::Call 'kernel32::CloseHandle(p r3)'
    Quit
  ${EndIf}
  ; Keep the shortcut target app-specific so Windows Search indexes Conduit.
  ; The approved task exists even when its optional sign-in trigger is off.
  ReadRegStr $0 HKLM "Software\Conduit" "LaunchTaskName"
  ${If} $0 == ""
    MessageBox MB_ICONSTOP|MB_OK "Conduit's approved launch task is missing. Run Conduit setup again to repair it."
    SetErrorLevel 3
    Quit
  ${EndIf}
  nsExec::ExecToStack '"$SYSDIR\schtasks.exe" /Run /TN "$0"'
  Pop $1
  Pop $2
  ${If} $1 != "0"
    ; If the watcher launched Conduit moments before schtasks ran, suppress
    ; the duplicate-instance error and try signaling it to unhide instead.
    System::Call 'kernel32::OpenMutexW(i 0x00100000, i 0, w "Local\ConduitAppRunning") p .r3'
    ${If} $3 != 0
      System::Call 'kernel32::CloseHandle(p r3)'
      Sleep 250
      System::Call 'kernel32::OpenEventW(i 0x0002, i 0, w "Local\ConduitShowWindow") p .r3'
      ${If} $3 != 0
        System::Call 'kernel32::SetEvent(p r3)'
        System::Call 'kernel32::CloseHandle(p r3)'
      ${EndIf}
      Quit
    ${EndIf}
    MessageBox MB_ICONSTOP|MB_OK "Conduit could not start its approved launch task. Run Conduit setup again to repair it."
    SetErrorLevel 3
  ${EndIf}
SectionEnd
