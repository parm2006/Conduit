Unicode True
RequestExecutionLevel admin
SetCompressor /SOLID lzma

!ifndef CONDUIT_RELEASE_BUILD
!error "Build with scripts\\build_release.ps1; CONDUIT_RELEASE_BUILD is missing."
!endif

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "nsDialogs.nsh"
!include "WinMessages.nsh"

!define MUI_CUSTOMFUNCTION_ABORT OnUserAbort

!define PRODUCT_NAME "Conduit"
!define PRODUCT_VERSION "7.3.4"
!define FILE_VERSION "7.3.4.0"
!define SOURCE_URL "https://github.com/parm2006/Conduit/tree/v7.3.4"
!define UNINSTALL_KEY \
  "Software\Microsoft\Windows\CurrentVersion\Uninstall\Conduit"
!define NATIVE_HOST_NAME "com.conduit.browser_handoff"
!define CHROME_NMH_KEY "Software\Google\Chrome\NativeMessagingHosts\${NATIVE_HOST_NAME}"
!define EDGE_NMH_KEY "Software\Microsoft\Edge\NativeMessagingHosts\${NATIVE_HOST_NAME}"
; Must match app.startup.CURRENT_WIFI_PLACEHOLDER.
!define CURRENT_WIFI_PLACEHOLDER "(current Wi-Fi network)"

Name "${PRODUCT_NAME} ${PRODUCT_VERSION}"
OutFile "..\dist\Conduit-v${PRODUCT_VERSION}-Setup.exe"
InstallDir "$PROGRAMFILES64\Conduit"
!define MUI_ICON "..\app\assets\app_icon.ico"
!define MUI_UNICON "..\app\assets\app_icon.ico"
!define MUI_BGCOLOR "242424"
!define MUI_TEXTCOLOR "F2F2F2"
!define MUI_INSTFILESPAGE_COLORS "E8E8E8 303030"
!define MUI_LICENSEPAGE_BGCOLOR "303030"
!define MUI_CUSTOMFUNCTION_GUIINIT ThemeWindow
!define MUI_CUSTOMFUNCTION_UNGUIINIT un.ThemeWindow
BrandingText " "
SetFont "Segoe UI" 9
VIProductVersion "${FILE_VERSION}"
VIAddVersionKey "ProductName" "${PRODUCT_NAME}"
VIAddVersionKey "ProductVersion" "${PRODUCT_VERSION}"
VIAddVersionKey "FileVersion" "${FILE_VERSION}"
VIAddVersionKey "FileDescription" "Conduit installer"
VIAddVersionKey "LegalCopyright" "Conduit contributors; GPL-3.0-only"

Var FirewallConsentGranted
Var FirewallConsentYesButton
Var FirewallConsentNoButton
Var InstallComplete
Var TransactionFilesWritten
Var ExistingInstallState
Var StartupTaskName
Var StartupTaskAttempted
Var StartupHelperMode
Var StartupModeDropList
Var StartupNoteLabel
Var StartupWifiInput
Var StartupWifiAddBtn
Var StartupWifiCurrentBtn
Var StartupWifiList
Var StartupWifiRemoveBtn
Var StartupWifiStatus

!define MUI_PAGE_CUSTOMFUNCTION_SHOW Welcome
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_SHOW ThemeLicense
!define MUI_PAGE_HEADER_TEXT "License agreement"
!define MUI_PAGE_HEADER_SUBTEXT "Review the GNU General Public License before continuing."
!define MUI_LICENSEPAGE_TEXT_TOP "Conduit is open source software licensed under GPL v3."
!define MUI_LICENSEPAGE_TEXT_BOTTOM "Select I Agree to accept the license and continue."
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
Page custom FirewallConsentPage FirewallConsentLeave
Page custom StartupOptionsPage StartupOptionsLeave
!define MUI_PAGE_CUSTOMFUNCTION_SHOW ThemeProgress
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_SHOW Finish
!insertmacro MUI_PAGE_FINISH

!define MUI_PAGE_CUSTOMFUNCTION_SHOW un.ThemeConfirm
!insertmacro MUI_UNPAGE_CONFIRM
!define MUI_PAGE_CUSTOMFUNCTION_SHOW un.ThemeProgress
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

!include "WizardTheme.nsh"

!macro RegisterBrowserHandoffHost
  SetRegView 64
  DeleteRegKey HKCU "${CHROME_NMH_KEY}"
  DeleteRegKey HKCU "${EDGE_NMH_KEY}"
  WriteRegStr HKLM "${CHROME_NMH_KEY}" "" "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json"
  WriteRegStr HKLM "${EDGE_NMH_KEY}" "" "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json"
  SetRegView 32
  DeleteRegKey HKCU "${CHROME_NMH_KEY}"
  DeleteRegKey HKCU "${EDGE_NMH_KEY}"
  WriteRegStr HKLM "${CHROME_NMH_KEY}" "" "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json"
  WriteRegStr HKLM "${EDGE_NMH_KEY}" "" "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json"
!macroend

!macro UnregisterBrowserHandoffHost
  SetRegView 64
  DeleteRegKey HKLM "${CHROME_NMH_KEY}"
  DeleteRegKey HKLM "${EDGE_NMH_KEY}"
  SetRegView 32
  DeleteRegKey HKLM "${CHROME_NMH_KEY}"
  DeleteRegKey HKLM "${EDGE_NMH_KEY}"
!macroend

!macro DeleteBrowserHandoffFiles PREFIX
  Delete "$INSTDIR\BrowserHandoff\extension\manifest.json"
  Delete "$INSTDIR\BrowserHandoff\extension\background.js"
  Delete "$INSTDIR\BrowserHandoff\extension\open_window.js"
  Delete "$INSTDIR\BrowserHandoff\extension\protocol.js"
  Delete "$INSTDIR\BrowserHandoff\extension\snapshot.js"
  Delete "$INSTDIR\BrowserHandoff\extension\url_policy.js"
  Delete "$INSTDIR\BrowserHandoff\extension\popup.html"
  Delete "$INSTDIR\BrowserHandoff\extension\popup.js"

  StrCpy $9 0
${PREFIX}_bh_ext_dir_loop:
  IfFileExists "$INSTDIR\BrowserHandoff\extension\*.*" 0 ${PREFIX}_bh_ext_dir_done
  ClearErrors
  RMDir "$INSTDIR\BrowserHandoff\extension"
  IfFileExists "$INSTDIR\BrowserHandoff\extension\*.*" 0 ${PREFIX}_bh_ext_dir_done
  IntOp $9 $9 + 1
  ${If} $9 < 15
    Sleep 150
    Goto ${PREFIX}_bh_ext_dir_loop
  ${EndIf}
${PREFIX}_bh_ext_dir_done:

  Delete "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json"

  StrCpy $9 0
${PREFIX}_bh_host_loop:
  IfFileExists "$INSTDIR\BrowserHandoff\ConduitBrowserHost.exe" 0 ${PREFIX}_bh_host_done
  ClearErrors
  Delete "$INSTDIR\BrowserHandoff\ConduitBrowserHost.exe"
  IfFileExists "$INSTDIR\BrowserHandoff\ConduitBrowserHost.exe" 0 ${PREFIX}_bh_host_done
  IntOp $9 $9 + 1
  ${If} $9 < 30
    Sleep 150
    Goto ${PREFIX}_bh_host_loop
  ${EndIf}
${PREFIX}_bh_host_done:

  StrCpy $9 0
${PREFIX}_bh_dir_loop:
  IfFileExists "$INSTDIR\BrowserHandoff\*.*" 0 ${PREFIX}_bh_dir_done
  ClearErrors
  RMDir "$INSTDIR\BrowserHandoff"
  IfFileExists "$INSTDIR\BrowserHandoff\*.*" 0 ${PREFIX}_bh_dir_done
  IntOp $9 $9 + 1
  ${If} $9 < 15
    Sleep 150
    Goto ${PREFIX}_bh_dir_loop
  ${EndIf}
${PREFIX}_bh_dir_done:

  ClearErrors
  IfFileExists "$INSTDIR\BrowserHandoff\ConduitBrowserHost.exe" ${PREFIX}_bh_failed
  IfFileExists "$INSTDIR\BrowserHandoff\${NATIVE_HOST_NAME}.json" ${PREFIX}_bh_failed
  IfFileExists "$INSTDIR\BrowserHandoff\extension\*.*" ${PREFIX}_bh_failed
  IfFileExists "$INSTDIR\BrowserHandoff\*.*" ${PREFIX}_bh_failed
  Goto ${PREFIX}_bh_ok
${PREFIX}_bh_failed:
  SetErrors
${PREFIX}_bh_ok:
!macroend

!macro ClearPyInstallerEnv
  System::Call 'kernel32::SetEnvironmentVariableW(w "_PYI_APPLICATION_HOME_DIR", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "_PYI_ARCHIVE_FILE", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "_PYI_PARENT_PROCESS_LEVEL", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "_PYI_SPLASH_IPC", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "_MEIPASS", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "_MEIPASS2", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "OPENSSL_MODULES", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONHOME", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONPATH", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "TCL_LIBRARY", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "TK_LIBRARY", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYINSTALLER_RESET_ENVIRONMENT", w "1")'
!macroend

Function .onInit
  !insertmacro ClearPyInstallerEnv
  StrCpy $INSTDIR "$PROGRAMFILES64\Conduit"
  StrCpy $FirewallConsentGranted "0"
  StrCpy $InstallComplete "0"
  StrCpy $TransactionFilesWritten "0"
  StrCpy $ExistingInstallState "fresh"
  StrCpy $StartupTaskAttempted "0"
  StrCpy $StartupHelperMode "manual"
  IfSilent silent_install interactive_install

silent_install:
  MessageBox MB_ICONSTOP|MB_OK \
    "Silent installation is not supported because firewall consent is required."
  SetErrorLevel 2
  Quit

interactive_install:
  Call ClassifyExistingInstall
FunctionEnd

Function ClassifyExistingInstall
  ; Classify without mutating disk. Every directory and every unknown filename
  ; fails closed, even when valid Conduit registry metadata is present.
  FindFirst $2 $3 "$INSTDIR\*"
  IfErrors classify_done

classify_next_entry:
  StrCmp $3 "" classify_scan_done
  StrCmp $3 "." classify_advance
  StrCmp $3 ".." classify_advance
  IfFileExists "$INSTDIR\$3\*.*" 0 classify_check_root_file

  StrCmp $3 "BrowserHandoff" 0 unknown_install_contents
  Call ClassifyBrowserHandoffDir
  StrCmp $8 "ok" classify_allowed_entry unknown_install_contents

classify_check_root_file:
  StrCmp $3 "ConduitLauncher.exe" classify_allowed_entry
  StrCmp $3 "Conduit.exe" classify_allowed_entry
  StrCmp $3 "Uninstall.exe" classify_allowed_entry
  StrCmp $3 "Conduit Source.url" classify_allowed_entry
  StrCmp $3 "Conduit.installing" classify_allowed_entry
  StrCmp $3 "THIRD_PARTY_NOTICES.txt" classify_allowed_entry
  StrCmp $3 "LICENSE" classify_allowed_entry
  Goto unknown_install_contents

classify_allowed_entry:
  StrCpy $ExistingInstallState "partial"

classify_advance:
  FindNext $2 $3
  Goto classify_next_entry

classify_scan_done:
  FindClose $2
  ${If} $ExistingInstallState == "partial"
    IfFileExists "$INSTDIR\Conduit.exe" 0 classify_done
    IfFileExists "$INSTDIR\Uninstall.exe" 0 classify_done
    ReadRegStr $0 HKLM "Software\Conduit" "InstallDir"
    ReadRegStr $1 HKLM "${UNINSTALL_KEY}" "UninstallString"
    StrCmp $0 "$INSTDIR" 0 classify_done
    StrCmp $1 '"$INSTDIR\Uninstall.exe"' 0 classify_done
    StrCpy $ExistingInstallState "upgrade"
  ${EndIf}

classify_done:
  ClearErrors
  Return

unknown_install_contents:
  FindClose $2
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit setup found an unknown file or folder in $INSTDIR. Setup will not overwrite it. Remove or move the unknown content, then retry."
  SetErrorLevel 3
  Quit
FunctionEnd

Function ClassifyBrowserHandoffDir
  StrCpy $8 "unknown"
  FindFirst $4 $5 "$INSTDIR\BrowserHandoff\*"
  IfErrors bh_dir_done

bh_dir_next:
  StrCmp $5 "" bh_dir_ok
  StrCmp $5 "." bh_dir_advance
  StrCmp $5 ".." bh_dir_advance
  IfFileExists "$INSTDIR\BrowserHandoff\$5\*.*" 0 bh_dir_check_file

  StrCmp $5 "extension" 0 bh_dir_close_unknown
  Call ClassifyBrowserExtensionDir
  StrCmp $8 "ok" bh_dir_advance bh_dir_close_unknown

bh_dir_check_file:
  StrCmp $5 "ConduitBrowserHost.exe" bh_dir_advance
  StrCmp $5 "${NATIVE_HOST_NAME}.json" bh_dir_advance
  Goto bh_dir_close_unknown

bh_dir_advance:
  FindNext $4 $5
  Goto bh_dir_next

bh_dir_ok:
  StrCpy $8 "ok"
  Goto bh_dir_close
bh_dir_close_unknown:
  StrCpy $8 "unknown"
bh_dir_close:
  FindClose $4
bh_dir_done:
  Return
FunctionEnd

Function ClassifyBrowserExtensionDir
  StrCpy $8 "unknown"
  FindFirst $6 $7 "$INSTDIR\BrowserHandoff\extension\*"
  IfErrors ext_dir_done

ext_dir_next:
  StrCmp $7 "" ext_dir_ok
  StrCmp $7 "." ext_dir_advance
  StrCmp $7 ".." ext_dir_advance
  IfFileExists "$INSTDIR\BrowserHandoff\extension\$7\*.*" ext_dir_close_unknown

  StrCmp $7 "manifest.json" ext_dir_advance
  StrCmp $7 "background.js" ext_dir_advance
  StrCmp $7 "open_window.js" ext_dir_advance
  StrCmp $7 "protocol.js" ext_dir_advance
  StrCmp $7 "snapshot.js" ext_dir_advance
  StrCmp $7 "url_policy.js" ext_dir_advance
  StrCmp $7 "popup.html" ext_dir_advance
  StrCmp $7 "popup.js" ext_dir_advance
  Goto ext_dir_close_unknown

ext_dir_advance:
  FindNext $6 $7
  Goto ext_dir_next

ext_dir_ok:
  StrCpy $8 "ok"
  Goto ext_dir_close
ext_dir_close_unknown:
  StrCpy $8 "unknown"
ext_dir_close:
  FindClose $6
ext_dir_done:
  Return
FunctionEnd

Function PreflightUpgrade
  IfFileExists "$INSTDIR\Conduit.upgrade-lock-test" upgrade_reserved_exists 0

  StrCpy $9 0
upgrade_lock_retry_loop:
  ClearErrors
  Rename "$INSTDIR\Conduit.exe" "$INSTDIR\Conduit.upgrade-lock-test"
  IfErrors 0 upgrade_lock_renamed
  IntOp $9 $9 + 1
  ${If} $9 < 25
    Sleep 200
    Goto upgrade_lock_retry_loop
  ${EndIf}
  Goto upgrade_executable_locked

upgrade_lock_renamed:
  ClearErrors
  Rename "$INSTDIR\Conduit.upgrade-lock-test" "$INSTDIR\Conduit.exe"
  IfErrors upgrade_restore_failed
  Return

upgrade_reserved_exists:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit cannot verify the existing installation because $INSTDIR\Conduit.upgrade-lock-test already exists. Remove that recovery file only after confirming Conduit.exe is present, then retry."
  SetErrorLevel 3
  Quit

upgrade_executable_locked:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit appears to be running or locked. Close Conduit completely, then run setup again. The existing installation was not removed."
  SetErrorLevel 3
  Quit

upgrade_restore_failed:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit could not restore its lock test. Rename $INSTDIR\Conduit.upgrade-lock-test to $INSTDIR\Conduit.exe, then retry setup. The existing uninstaller was not started."
  SetErrorLevel 3
  Quit
FunctionEnd

Function CleanupPartialInstall
  ; These are the complete installer-owned file allowlist. Never execute them.
  !insertmacro UnregisterBrowserHandoffHost
  ClearErrors
  !insertmacro DeleteBrowserHandoffFiles "partial"
  IfErrors partial_cleanup_failed
  Delete "$INSTDIR\ConduitLauncher.exe"
  Delete "$INSTDIR\Conduit.exe"
  Delete "$INSTDIR\Conduit Source.url"
  Delete "$INSTDIR\Conduit.installing"
  Delete "$INSTDIR\THIRD_PARTY_NOTICES.txt"
  Delete "$INSTDIR\LICENSE"
  IfErrors partial_cleanup_failed

  StrCpy $9 0
partial_uninst_del_loop:
  ClearErrors
  Delete "$INSTDIR\Uninstall.exe"
  IfFileExists "$INSTDIR\Uninstall.exe" 0 partial_uninst_deleted
  IntOp $9 $9 + 1
  ${If} $9 < 15
    Sleep 150
    Goto partial_uninst_del_loop
  ${EndIf}
  Goto partial_cleanup_failed
partial_uninst_deleted:

  StrCpy $9 0
partial_rmdir_loop:
  IfFileExists "$INSTDIR\*.*" 0 partial_rmdir_done
  ClearErrors
  RMDir "$INSTDIR"
  IfFileExists "$INSTDIR\*.*" 0 partial_rmdir_done
  IntOp $9 $9 + 1
  ${If} $9 < 15
    Sleep 150
    Goto partial_rmdir_loop
  ${EndIf}
  Goto partial_cleanup_failed
partial_rmdir_done:

  Delete "$DESKTOP\Conduit.lnk"
  Delete "$SMPROGRAMS\Conduit.lnk"
  DeleteRegKey HKLM "${UNINSTALL_KEY}"
  DeleteRegKey HKLM "Software\Conduit"
  Return

partial_cleanup_failed:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit could not remove its incomplete installer-owned files. Close Conduit and retry. Unknown files were not removed."
  SetErrorLevel 3
  Quit
FunctionEnd

Function CleanupUpgradeRemnants
  ; The verified old uninstaller owns removal. Clean only the same known files
  ; if an older uninstaller leaves installer-owned remnants behind.
  !insertmacro UnregisterBrowserHandoffHost
  StrCpy $9 0
upgrade_conduit_del_loop:
  ClearErrors
  Delete "$INSTDIR\Conduit.exe"
  IfFileExists "$INSTDIR\Conduit.exe" 0 upgrade_conduit_deleted
  IntOp $9 $9 + 1
  ${If} $9 < 30
    Sleep 150
    Goto upgrade_conduit_del_loop
  ${EndIf}
  Goto upgrade_cleanup_executable_locked
upgrade_conduit_deleted:

  StrCpy $9 0
upgrade_launcher_del_loop:
  ClearErrors
  Delete "$INSTDIR\ConduitLauncher.exe"
  IfFileExists "$INSTDIR\ConduitLauncher.exe" 0 upgrade_launcher_deleted
  IntOp $9 $9 + 1
  ${If} $9 < 20
    Sleep 150
    Goto upgrade_launcher_del_loop
  ${EndIf}
  Goto upgrade_cleanup_failed
upgrade_launcher_deleted:

  ClearErrors
  Delete "$INSTDIR\Conduit Source.url"
  Delete "$INSTDIR\Conduit.installing"
  Delete "$INSTDIR\THIRD_PARTY_NOTICES.txt"
  Delete "$INSTDIR\LICENSE"
  IfErrors upgrade_cleanup_failed

  StrCpy $9 0
upgrade_uninst_del_loop:
  ClearErrors
  Delete "$INSTDIR\Uninstall.exe"
  IfFileExists "$INSTDIR\Uninstall.exe" 0 upgrade_uninst_deleted
  IntOp $9 $9 + 1
  ${If} $9 < 30
    Sleep 150
    Goto upgrade_uninst_del_loop
  ${EndIf}
  Goto upgrade_cleanup_failed
upgrade_uninst_deleted:

  ClearErrors
  !insertmacro DeleteBrowserHandoffFiles "upgrade"
  IfErrors upgrade_cleanup_failed
  Return

upgrade_cleanup_executable_locked:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit.exe is still in use. Close Conduit completely, then retry setup. The new version was not installed."
  SetErrorLevel 3
  Quit

upgrade_cleanup_failed:
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit could not remove an installer-owned file left by the previous version. Close Conduit completely, then retry setup."
  SetErrorLevel 3
  Quit
FunctionEnd

Function PrepareExistingInstall
  ${If} $ExistingInstallState == "upgrade"
    Call PreflightUpgrade
  ${ElseIf} $ExistingInstallState == "partial"
    Call CleanupPartialInstall
  ${EndIf}
FunctionEnd

Function FirewallConsentPage
  !insertmacro MUI_HEADER_TEXT "Private network access" "Allow nearby computers to connect to Conduit Server."
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}

  !insertmacro Surface $0
  !insertmacro CleanFooter
  !insertmacro CaptionLine 0 0 100% 30u "Allow connections from the local subnet on Private networks only. Public networks remain blocked." $BodyFont "F2F2F2"
  !insertmacro CaptionLine 0 32u 100% 16u "TCP 28903-28905     /     UDP 28906" $SmallFont "78BBF2"
  !insertmacro CaptionLine 0 52u 100% 31u "If Windows has a matching block, setup may disable only that exact executable rule for Conduit." $SmallFont "C4C4C4"

  ${NSD_CreateButton} 8% 85u 84% 22u "Yes - Continue"
  Pop $FirewallConsentYesButton
  !insertmacro ThemeButton $FirewallConsentYesButton
  ${NSD_OnClick} $FirewallConsentYesButton FirewallConsentYes

  ${NSD_CreateButton} 8% 114u 84% 22u \
    "No - Cancel installation"
  Pop $FirewallConsentNoButton
  !insertmacro ThemeButton $FirewallConsentNoButton
  ${NSD_OnClick} $FirewallConsentNoButton FirewallConsentNo

  GetDlgItem $0 $HWNDPARENT 1
  EnableWindow $0 0
  nsDialogs::Show
FunctionEnd

Function FirewallConsentYes
  Pop $0
  ${If} $FirewallConsentGranted == "denied"
    Return
  ${EndIf}
  StrCpy $FirewallConsentGranted "1"
  GetDlgItem $0 $HWNDPARENT 1
  EnableWindow $0 1
  SendMessage $HWNDPARENT ${WM_COMMAND} 1 0
FunctionEnd

Function FirewallConsentNo
  Pop $0
  StrCpy $FirewallConsentGranted "denied"
  EnableWindow $FirewallConsentYesButton 0
  EnableWindow $FirewallConsentNoButton 0
  SetErrorLevel 2
  SendMessage $HWNDPARENT ${WM_COMMAND} 2 0
FunctionEnd

Function FirewallConsentLeave
  ${If} $FirewallConsentGranted != "1"
    SetErrorLevel 2
    Quit
  ${EndIf}
FunctionEnd

Function StartupOptionsPage
  !insertmacro MUI_HEADER_TEXT "Startup" "Choose when Conduit opens automatically."
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}

  !insertmacro Surface $0
  !insertmacro CleanFooter

  ${NSD_CreateLabel} 0 2u 44% 12u "Open on startup:"
  Pop $1
  SetCtlColors $1 "F2F2F2" "${MUI_BGCOLOR}"
  SendMessage $1 ${WM_SETFONT} $BodyFont 1

  ${NSD_CreateDropList} 46% 0u 54% 64u ""
  Pop $StartupModeDropList
  SetCtlColors $StartupModeDropList "F2F2F2" "303030"
  SendMessage $StartupModeDropList ${WM_SETFONT} $SmallFont 1
  System::Call 'uxtheme::SetWindowTheme(p $StartupModeDropList, w "DarkMode_CFD", p 0)'
  ${NSD_CB_AddString} $StartupModeDropList "Manual (shortcuts only)"
  ${NSD_CB_AddString} $StartupModeDropList "Always (at Windows sign-in)"
  ${NSD_CB_AddString} $StartupModeDropList "Specific Wi-Fi networks only"
  ${If} $StartupHelperMode == "enable"
    SendMessage $StartupModeDropList ${CB_SETCURSEL} 1 0
  ${ElseIf} $StartupHelperMode == "wifi"
    SendMessage $StartupModeDropList ${CB_SETCURSEL} 2 0
  ${Else}
    SendMessage $StartupModeDropList ${CB_SETCURSEL} 0 0
  ${EndIf}
  ${NSD_OnChange} $StartupModeDropList StartupModeChanged

  ${NSD_CreateLabel} 0 18u 100% 16u ""
  Pop $StartupNoteLabel
  SetCtlColors $StartupNoteLabel "C4C4C4" "${MUI_BGCOLOR}"
  SendMessage $StartupNoteLabel ${WM_SETFONT} $SmallFont 1

  ${NSD_CreateText} 0 36u 52% 14u ""
  Pop $StartupWifiInput
  SetCtlColors $StartupWifiInput "F2F2F2" "303030"
  SendMessage $StartupWifiInput ${WM_SETFONT} $SmallFont 1
  SendMessage $StartupWifiInput ${EM_SETCUEBANNER} 0 "STR:Wi-Fi name (case sensitive)"

  ${NSD_CreateButton} 54% 36u 15% 14u "Add"
  Pop $StartupWifiAddBtn
  !insertmacro ThemeButton $StartupWifiAddBtn
  ${NSD_OnClick} $StartupWifiAddBtn StartupAddWifi

  ${NSD_CreateButton} 71% 36u 29% 14u "+ Current Wi-Fi"
  Pop $StartupWifiCurrentBtn
  !insertmacro ThemeButton $StartupWifiCurrentBtn
  ${NSD_OnClick} $StartupWifiCurrentBtn StartupAddCurrentWifi

  nsDialogs::CreateControl LISTBOX ${WS_VISIBLE}|${WS_CHILD}|${WS_TABSTOP}|${WS_VSCROLL}|${WS_BORDER}|${LBS_NOTIFY}|${LBS_NOINTEGRALHEIGHT} ${WS_EX_CLIENTEDGE} 0 54u 76% 62u ""
  Pop $StartupWifiList
  SetCtlColors $StartupWifiList "F2F2F2" "303030"
  SendMessage $StartupWifiList ${WM_SETFONT} $SmallFont 1

  ${NSD_CreateButton} 78% 54u 22% 15u "Remove"
  Pop $StartupWifiRemoveBtn
  !insertmacro ThemeButton $StartupWifiRemoveBtn
  ${NSD_OnClick} $StartupWifiRemoveBtn StartupRemoveWifi

  ${NSD_CreateLabel} 0 120u 100% 16u ""
  Pop $StartupWifiStatus
  SetCtlColors $StartupWifiStatus "F4CC58" "${MUI_BGCOLOR}"
  SendMessage $StartupWifiStatus ${WM_SETFONT} $SmallFont 1

  Call UpdateStartupPageVisibility
  GetDlgItem $0 $HWNDPARENT 1
  EnableWindow $0 1
  nsDialogs::Show
FunctionEnd

Function StartupModeChanged
  Pop $0
  SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:"
  Call UpdateStartupPageVisibility
FunctionEnd

Function UpdateStartupPageVisibility
  SendMessage $StartupModeDropList ${CB_GETCURSEL} 0 0 $0
  ${If} $0 == 1
    StrCpy $StartupHelperMode "enable"
    SendMessage $StartupNoteLabel ${WM_SETTEXT} 0 "STR:Open Conduit automatically when you sign in to Windows."
    StrCpy $1 ${SW_HIDE}
  ${ElseIf} $0 == 2
    StrCpy $StartupHelperMode "wifi"
    ${NSD_LB_GetCount} $StartupWifiList $2
    SendMessage $StartupNoteLabel ${WM_SETTEXT} 0 "STR:Open at sign-in or when joining a listed Wi-Fi network ($2/10 saved)."
    StrCpy $1 ${SW_SHOW}
  ${Else}
    StrCpy $StartupHelperMode "manual"
    SendMessage $StartupNoteLabel ${WM_SETTEXT} 0 "STR:Open Conduit manually from the Start menu or desktop shortcut."
    StrCpy $1 ${SW_HIDE}
  ${EndIf}
  ShowWindow $StartupWifiInput $1
  ShowWindow $StartupWifiAddBtn $1
  ShowWindow $StartupWifiCurrentBtn $1
  ShowWindow $StartupWifiList $1
  ShowWindow $StartupWifiRemoveBtn $1
  ShowWindow $StartupWifiStatus $1
FunctionEnd

Function AddWifiNameToList
  StrCpy $8 "err"
  ${If} $0 == ""
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Enter a printable Wi-Fi name of 1-32 UTF-8 bytes."
    Return
  ${EndIf}
  StrCpy $2 0
  StrCpy $4 "0"
wifi_ws_loop:
  StrCpy $3 $0 1 $2
  StrCmp $3 "" wifi_ws_done
  StrCmp $3 " " wifi_ws_next
  StrCmp $3 "$\t" wifi_ws_next
  StrCpy $4 "1"
  Goto wifi_ws_done
wifi_ws_next:
  IntOp $2 $2 + 1
  Goto wifi_ws_loop
wifi_ws_done:
  ${If} $4 == "0"
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Enter a printable Wi-Fi name of 1-32 UTF-8 bytes."
    Return
  ${EndIf}
  System::Call 'kernel32::WideCharToMultiByte(i 65001, i 0, w r0, i -1, p 0, i 0, p 0, p 0) i .r1'
  ${If} $1 < 2
  ${OrIf} $1 > 33
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Enter a printable Wi-Fi name of 1-32 UTF-8 bytes."
    Return
  ${EndIf}
  ${NSD_LB_GetCount} $StartupWifiList $1
  ${If} $1 >= 10
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:You can add up to 10 Wi-Fi networks."
    Return
  ${EndIf}
  StrCpy $2 0
wifi_dup_loop:
  ${If} $2 >= $1
    Goto wifi_dup_done
  ${EndIf}
  System::Call 'user32::SendMessage(p $StartupWifiList, i ${LB_GETTEXT}, p r2, t .s)'
  Pop $3
  StrCmpS $3 $0 0 wifi_dup_next
  SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:That network is already listed."
  Return
wifi_dup_next:
  IntOp $2 $2 + 1
  Goto wifi_dup_loop
wifi_dup_done:
  ${NSD_LB_AddString} $StartupWifiList "$0"
  SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:"
  StrCpy $8 "ok"
  Call UpdateStartupPageVisibility
FunctionEnd

Function StartupAddWifi
  Pop $0
  ${NSD_GetText} $StartupWifiInput $0
  Call AddWifiNameToList
  ${If} $8 == "ok"
    SendMessage $StartupWifiInput ${WM_SETTEXT} 0 "STR:"
  ${EndIf}
FunctionEnd

Function StartupAddCurrentWifi
  Pop $0
  ; Setup itself never queries Wi-Fi APIs. The installed Conduit startup helper
  ; replaces this placeholder with the connected network name after install.
  StrCpy $0 "${CURRENT_WIFI_PLACEHOLDER}"
  Call AddWifiNameToList
  ${If} $8 == "ok"
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Conduit saves the Wi-Fi you are connected to when Setup finishes."
  ${EndIf}
FunctionEnd

Function StartupRemoveWifi
  Pop $0
  SendMessage $StartupWifiList ${LB_GETCURSEL} 0 0 $1
  ${If} $1 >= 0
    SendMessage $StartupWifiList ${LB_DELETESTRING} $1 0
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:"
    Call UpdateStartupPageVisibility
  ${EndIf}
FunctionEnd

Function StartupOptionsLeave
  ${If} $StartupHelperMode != "wifi"
    Return
  ${EndIf}
  ${NSD_GetText} $StartupWifiInput $0
  ${If} $0 != ""
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Click Add to add that network, or clear the text box."
    Abort
  ${EndIf}
  ${NSD_LB_GetCount} $StartupWifiList $1
  ${If} $1 < 1
  ${OrIf} $1 > 10
    SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Add between 1 and 10 Wi-Fi networks before installing."
    Abort
  ${EndIf}
  InitPluginsDir
  ClearErrors
  FileOpen $3 "$PLUGINSDIR\wifi-networks.txt" w
  IfErrors wifi_write_failed
  FileWriteWord $3 0xFEFF
  StrCpy $2 0
wifi_write_loop:
  ${If} $2 >= $1
    Goto wifi_write_done
  ${EndIf}
  System::Call 'user32::SendMessage(p $StartupWifiList, i ${LB_GETTEXT}, p r2, t .s)'
  Pop $4
  FileWriteUTF16LE $3 "$4$\r$\n"
  IntOp $2 $2 + 1
  Goto wifi_write_loop
wifi_write_done:
  FileClose $3
  IfErrors wifi_write_failed
  Return
wifi_write_failed:
  SendMessage $StartupWifiStatus ${WM_SETTEXT} 0 "STR:Could not prepare the Wi-Fi network list. Retry or pick Manual."
  Abort
FunctionEnd

Function RollbackInstall
  ; The repair helper owns all firewall rollback before it returns failure.
  ; Before repair runs, this installer has not changed firewall state.
  Call CleanupTransactionFiles
FunctionEnd

Function CleanupTransactionFiles
  ${If} $StartupTaskAttempted == "1"
    ExecWait '"$INSTDIR\Conduit.exe" --conduit-startup-helper remove' $0
    ${If} $0 != 0
      MessageBox MB_ICONSTOP|MB_OK "Conduit could not remove its approved launch task. Setup preserved the installed files so you can retry setup or uninstall as administrator."
      SetErrorLevel 3
      Quit
    ${EndIf}
  ${EndIf}
  !insertmacro UnregisterBrowserHandoffHost
  !insertmacro DeleteBrowserHandoffFiles "rollback"
  Delete "$DESKTOP\Conduit.lnk"
  Delete "$SMPROGRAMS\Conduit.lnk"
  Delete "$INSTDIR\Uninstall.exe"
  Delete "$INSTDIR\Conduit Source.url"
  Delete "$INSTDIR\Conduit.installing"
  Delete "$INSTDIR\THIRD_PARTY_NOTICES.txt"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\ConduitLauncher.exe"
  Delete "$INSTDIR\Conduit.exe"
  DeleteRegKey HKLM "${UNINSTALL_KEY}"
  DeleteRegKey HKLM "Software\Conduit"
  RMDir "$INSTDIR"
FunctionEnd

Function OnUserAbort
  ${If} $InstallComplete != "1"
    ${If} $TransactionFilesWritten == "1"
      Call RollbackInstall
    ${EndIf}
  ${EndIf}
FunctionEnd

Function AbortAfterRollback
  Call RollbackInstall
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit setup failed: Windows Firewall setup failed (exit code $R0). Conduit was not installed."
  SetErrorLevel 3
  Quit
FunctionEnd

Section "Conduit" SEC_CONDUIT
  ; Consent is complete. Do not allow interruption once an existing packaged
  ; install or partial remnant can be mutated.
  GetDlgItem $2 $HWNDPARENT 2
  EnableWindow $2 0
  Call PrepareExistingInstall

  ${If} $ExistingInstallState == "upgrade"
    !insertmacro UnregisterBrowserHandoffHost
    !insertmacro ClearPyInstallerEnv
    ExecWait '"$INSTDIR\Uninstall.exe" /S _?=$INSTDIR' $0
    ${If} $0 != 0
      MessageBox MB_ICONSTOP|MB_OK \
        "Conduit setup failed: the existing Conduit uninstaller exited with code $0 (it could not remove the previous version's scheduled startup tasks or run Conduit.exe).$\r$\n$\r$\nClose Conduit completely and retry setup as administrator. The new version was not installed."
      SetErrorLevel 3
      Quit
    ${EndIf}
    ; _?= keeps the old uninstaller in place so ExecWait observes its real
    ; completion. The elevated parent can delete that exact verified file once
    ; it returns, then enumerate rather than confusing existence with content.
    Call CleanupUpgradeRemnants
    FindFirst $2 $3 "$INSTDIR\*"
    IfErrors upgrade_ready

upgrade_check_next_entry:
    StrCmp $3 "" upgrade_scan_empty
    StrCmp $3 "." upgrade_check_advance
    StrCmp $3 ".." upgrade_check_advance
    FindClose $2
    Goto upgrade_directory_not_empty

upgrade_check_advance:
    FindNext $2 $3
    Goto upgrade_check_next_entry

upgrade_scan_empty:
    FindClose $2
    Goto upgrade_ready

upgrade_directory_not_empty:
    MessageBox MB_ICONSTOP|MB_OK \
      "The previous Conduit installation left files behind in $INSTDIR. The new version was not installed."
    SetErrorLevel 3
    Quit

upgrade_ready:
    ClearErrors
  ${EndIf}

  SetOutPath "$INSTDIR"
  File "..\dist\ConduitLauncher.exe"
  File "/oname=Conduit.exe" "..\dist\Conduit-v${PRODUCT_VERSION}.exe"
  File "..\LICENSE"
  File "..\build\THIRD_PARTY_NOTICES.txt"
  ClearErrors
  FileOpen $1 "$INSTDIR\Conduit.installing" w
  IfErrors marker_write_failed
  FileClose $1
  StrCpy $TransactionFilesWritten "1"
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  SetOutPath "$INSTDIR\BrowserHandoff"
  File "..\dist\ConduitBrowserHost.exe"
  File "..\build\browser-handoff\${NATIVE_HOST_NAME}.json"
  SetOutPath "$INSTDIR\BrowserHandoff\extension"
  File "..\build\browser-handoff-extension\manifest.json"
  File "..\build\browser-handoff-extension\background.js"
  File "..\build\browser-handoff-extension\open_window.js"
  File "..\build\browser-handoff-extension\protocol.js"
  File "..\build\browser-handoff-extension\snapshot.js"
  File "..\build\browser-handoff-extension\url_policy.js"
  File "..\build\browser-handoff-extension\popup.html"
  File "..\build\browser-handoff-extension\popup.js"
  SetOutPath "$INSTDIR"

  FileOpen $1 "$INSTDIR\Conduit Source.url" w
  FileWrite $1 "[InternetShortcut]$\r$\nURL=${SOURCE_URL}$\r$\n"
  FileClose $1

  WriteRegStr HKLM "Software\Conduit" "InstallDir" "$INSTDIR"
  WriteRegStr HKLM "${UNINSTALL_KEY}" "DisplayName" "${PRODUCT_NAME}"
  WriteRegStr HKLM "${UNINSTALL_KEY}" \
    "DisplayVersion" "${PRODUCT_VERSION}"
  WriteRegStr HKLM "${UNINSTALL_KEY}" \
    "DisplayIcon" "$INSTDIR\Conduit.exe"
  WriteRegStr HKLM "${UNINSTALL_KEY}" \
    "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKLM "${UNINSTALL_KEY}" "URLInfoAbout" "${SOURCE_URL}"
  WriteRegDWORD HKLM "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINSTALL_KEY}" "NoRepair" 1

  ; Repair performs its own effective reinspection and rollback. Keep it as
  ; the final fallible step so no later installer failure can strand disabled
  ; conflict rules outside that exact-object transaction.
  StrCpy $StartupTaskAttempted "1"
  ${If} $StartupHelperMode == "wifi"
    ExecWait '"$INSTDIR\Conduit.exe" --conduit-startup-helper wifi --networks-file "$PLUGINSDIR\wifi-networks.txt"' $0
  ${Else}
    ExecWait '"$INSTDIR\Conduit.exe" --conduit-startup-helper $StartupHelperMode' $0
  ${EndIf}
  ${If} $0 != 0
    StrCpy $R0 $0
    Call RollbackInstall
    MessageBox MB_ICONSTOP|MB_OK "Conduit setup failed: could not configure automatic startup (exit code $R0). Setup was rolled back."
    SetErrorLevel 3
    Quit
  ${EndIf}
  ReadRegStr $StartupTaskName HKLM "Software\Conduit" "LaunchTaskName"
  ${If} $StartupTaskName == ""
    Call RollbackInstall
    MessageBox MB_ICONSTOP|MB_OK "Conduit setup failed: could not verify its approved launch task after registration. Setup was rolled back."
    SetErrorLevel 3
    Quit
  ${EndIf}
  CreateShortCut "$DESKTOP\Conduit.lnk" "$INSTDIR\ConduitLauncher.exe" "" "$INSTDIR\Conduit.exe" 0
  CreateShortCut "$SMPROGRAMS\Conduit.lnk" "$INSTDIR\ConduitLauncher.exe" "" "$INSTDIR\Conduit.exe" 0
  !insertmacro RegisterBrowserHandoffHost
  ExecWait \
    '"$INSTDIR\Conduit.exe" --conduit-firewall-helper repair --base-port 28903' $0
  ${If} $0 != 0
    StrCpy $R0 $0
    Call AbortAfterRollback
  ${EndIf}

  StrCpy $InstallComplete "1"
  Delete "$INSTDIR\Conduit.installing"
  Goto install_complete

marker_write_failed:
  Call CleanupTransactionFiles
  MessageBox MB_ICONSTOP|MB_OK \
    "Conduit could not create its installation recovery marker. No firewall rule was changed."
  SetErrorLevel 3
  Quit

install_complete:
SectionEnd

Section "Uninstall"
  !insertmacro ClearPyInstallerEnv
  ExecWait '"$INSTDIR\Conduit.exe" --conduit-startup-helper remove' $0
  ${If} $0 != 0
    IfSilent uninstall_startup_error_done 0
    MessageBox MB_ICONSTOP|MB_OK "Conduit could not remove its startup tasks (exit code $0). Uninstall was stopped; retry as administrator."
uninstall_startup_error_done:
    SetErrorLevel 3
    Quit
  ${EndIf}
  ExecWait \
    '"$INSTDIR\Conduit.exe" --conduit-firewall-helper remove' $0
  ${If} $0 != 0
    IfSilent uninstall_firewall_warning_done 0
    MessageBox MB_ICONEXCLAMATION|MB_OK \
      "Conduit could not remove its firewall rule. Windows policy may already have removed or may manage the rule. Uninstall will continue."
uninstall_firewall_warning_done:
  ${EndIf}

  !insertmacro UnregisterBrowserHandoffHost
  !insertmacro DeleteBrowserHandoffFiles "uninstall"
  Delete "$DESKTOP\Conduit.lnk"
  Delete "$SMPROGRAMS\Conduit.lnk"
  Delete "$INSTDIR\Conduit Source.url"
  Delete "$INSTDIR\THIRD_PARTY_NOTICES.txt"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\ConduitLauncher.exe"
  Delete "$INSTDIR\Conduit.exe"
  Delete "$INSTDIR\Uninstall.exe"
  DeleteRegKey HKLM "${UNINSTALL_KEY}"
  DeleteRegKey HKLM "Software\Conduit"
  RMDir "$INSTDIR"
SectionEnd
