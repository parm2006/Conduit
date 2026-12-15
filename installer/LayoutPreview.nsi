Unicode True
RequestExecutionLevel user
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
!define PRODUCT_VERSION "7.3.2-beta.1"
!define FILE_VERSION "7.3.2.1"
!define SOURCE_URL "https://github.com/parm2006/Conduit/tree/v7.3.2-beta.1"
!define UNINSTALL_KEY \
  "Software\Microsoft\Windows\CurrentVersion\Uninstall\Conduit"

Name "${PRODUCT_NAME} ${PRODUCT_VERSION}"
OutFile "..\dist\LayoutPreview.exe"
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

!define MUI_PAGE_CUSTOMFUNCTION_SHOW Welcome
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_SHOW ThemeLicense
!define MUI_PAGE_HEADER_TEXT "License agreement"
!define MUI_PAGE_HEADER_SUBTEXT "Review the GNU General Public License before continuing."
!define MUI_LICENSEPAGE_TEXT_TOP "Conduit is open source software licensed under GPL v3."
!define MUI_LICENSEPAGE_TEXT_BOTTOM "Select I Agree to accept the license and continue."
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
Page custom FirewallConsentPage FirewallConsentLeave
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


Function OnUserAbort
FunctionEnd
Section
Sleep 900
SectionEnd
Section "Uninstall"
SectionEnd
