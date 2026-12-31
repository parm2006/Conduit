; Shared Conduit surfaces for the NSIS setup and removal wizards.
Var TitleFont
Var BodyFont
Var SmallFont

!macro Surface Control
  SetCtlColors ${Control} "${MUI_TEXTCOLOR}" "${MUI_BGCOLOR}"
!macroend

!macro ThemeButton Control
  System::Call 'uxtheme::SetWindowTheme(p ${Control}, w "DarkMode_Explorer", p 0)'
!macroend

!macro CaptionLine X Y Width Height Text Font Color
  ${NSD_CreateLabel} ${X} ${Y} ${Width} ${Height} "${Text}"
  Pop $1
  SetCtlColors $1 "${Color}" "${MUI_BGCOLOR}"
  SendMessage $1 ${WM_SETFONT} ${Font} 1
!macroend

!macro CleanFooter
  ShowWindow $mui.Line.Standard 0
  ShowWindow $mui.Line.FullWindow 0
  ShowWindow $mui.Branding.Background 0
  ShowWindow $mui.Branding.Text 0
!macroend

!macro ThemeFunctions Prefix
Function ${Prefix}ThemeWindow
  !insertmacro Surface $HWNDPARENT
  System::Call 'dwmapi::DwmSetWindowAttribute(p $HWNDPARENT, i 20, *i 1, i 4)'
  !insertmacro ThemeButton $mui.Button.Next
  !insertmacro ThemeButton $mui.Button.Back
  !insertmacro ThemeButton $mui.Button.Cancel
  !insertmacro CleanFooter
  CreateFont $TitleFont "Segoe UI" 19 600
  CreateFont $BodyFont "Segoe UI" 11 400
  CreateFont $SmallFont "Segoe UI" 9 400
FunctionEnd

Function ${Prefix}ThemeProgress
  !insertmacro Surface $mui.InstFilesPage
  !insertmacro Surface $mui.InstFilesPage.Text
  !insertmacro ThemeButton $mui.InstFilesPage.ShowLogButton
  System::Call 'uxtheme::SetWindowTheme(p $mui.InstFilesPage.ProgressBar, w "", w "")'
  SendMessage $mui.InstFilesPage.ProgressBar 0x409 0 0xD6903B
  SendMessage $mui.InstFilesPage.ProgressBar 0x2001 0 0x404040
FunctionEnd
!macroend
!insertmacro ThemeFunctions ""
!insertmacro ThemeFunctions "un."

!macro Intro Page Title Body Hint
  !insertmacro CleanFooter
  ShowWindow $mui.${Page}Page.Image 0
  ShowWindow $mui.${Page}Page.Title 0
  ShowWindow $mui.${Page}Page.Text 0
  ${NSD_CreateIcon} 20u 20u 26u 26u ""
  Pop $1
  !insertmacro Surface $1
  ${NSD_SetIconFromInstaller} $1 $2
  !insertmacro CaptionLine 49u 25u 240u 18u "CONDUIT    /    ${PRODUCT_VERSION}" $SmallFont "78BBF2"
  !insertmacro CaptionLine 20u 54u 280u 32u "${Title}" $TitleFont "F2F2F2"
  !insertmacro CaptionLine 20u 93u 274u 52u "${Body}" $BodyFont "E4E4E4"
  !insertmacro CaptionLine 20u 153u 274u 32u "${Hint}" $SmallFont "BDBDBD"
!macroend

Function Welcome
  !insertmacro Intro Welcome "Set up Conduit" "Share a keyboard, mouse and clipboard across your PCs. Install Conduit on each computer you want to connect." "Close any running copy of Conduit before continuing."
FunctionEnd

Function Finish
  ${If} $ExistingInstallState == "upgrade"
    !insertmacro Intro Finish "Conduit is updated" "Conduit has been updated and will reopen automatically when you click Finish." "You can change when Conduit opens in Settings > Startup."
  ${Else}
    !insertmacro Intro Finish "Conduit is ready" "Open Conduit from the Start menu. Choose Server on the PC with your keyboard and mouse, then Client on the other PC." "You can change when Conduit opens in Settings > Startup."
  ${EndIf}
FunctionEnd

Function ThemeLicense
  !insertmacro CleanFooter
  !insertmacro Surface $mui.LicensePage
  !insertmacro Surface $mui.LicensePage.TopText
  !insertmacro Surface $mui.LicensePage.Text
  ; EM_SETCHARFORMAT, SCF_ALL, CHARFORMATW with CFM_COLOR.
  System::Alloc 92
  Pop $0
  System::Call '*$0(i 92, i 0x40000000, i 0, i 0, i 0, i 0xE8E8E8)'
  SendMessage $mui.LicensePage.LicenseText 0x444 4 $0
  System::Free $0
FunctionEnd

Function un.ThemeConfirm
  !insertmacro Surface $mui.UnConfirmPage
  !insertmacro Surface $mui.UnConfirmPage.Text
  !insertmacro Surface $mui.UnConfirmPage.DirectoryText
  SetCtlColors $mui.UnConfirmPage.Directory "F2F2F2" "303030"
FunctionEnd
