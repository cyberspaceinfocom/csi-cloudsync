; CSI CloudSync Windows NSIS Installer (.exe)
; Builds a 64-bit setup executable with Start Menu/Desktop shortcuts,
; .csisync file association, Add/Remove Programs registration, and clean Uninstall.exe.

!include "MUI2.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"

!ifndef APP_VERSION
  !define APP_VERSION "1.10.0"
!endif
!ifndef SOURCE_DIR
  !define SOURCE_DIR "..\..\build_win\CSI-CloudSync"
!endif
!ifndef ICON_PATH
  !define ICON_PATH "..\..\assets\csi-cloudsync.ico"
!endif
!ifndef LICENSE_PATH
  !define LICENSE_PATH "..\..\LICENSE"
!endif
!ifndef OUT_FILE
  !define OUT_FILE "..\..\dist\csi-cloudsync_${APP_VERSION}_windows_x64_setup.exe"
!endif

!define APP_NAME "CSI CloudSync"
!define APP_PUBLISHER "Cyber Space Infocom"
!define APP_URL "https://github.com/cyberspaceinfocom/csi-cloudsync"
!define APP_EXE "CSI-CloudSync.exe"
!define UNINSTALL_REG_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\CSI CloudSync"

Name "${APP_NAME} ${APP_VERSION}"
OutFile "${OUT_FILE}"
InstallDir "$PROGRAMFILES64\${APP_NAME}"
InstallDirRegKey HKLM "${UNINSTALL_REG_KEY}" "InstallLocation"
RequestExecutionLevel admin
Unicode True
SetCompressor /SOLID lzma

VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey "ProductName" "${APP_NAME}"
VIAddVersionKey "CompanyName" "${APP_PUBLISHER}"
VIAddVersionKey "FileDescription" "${APP_NAME} Setup Installer"
VIAddVersionKey "FileVersion" "${APP_VERSION}"
VIAddVersionKey "ProductVersion" "${APP_VERSION}"
VIAddVersionKey "LegalCopyright" "MIT License - ${APP_PUBLISHER}"

!define MUI_ICON "${ICON_PATH}"
!define MUI_UNICON "${ICON_PATH}"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "Launch ${APP_NAME} now"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${LICENSE_PATH}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

Function .onInit
  ${If} ${RunningX64}
    SetRegView 64
  ${Else}
    MessageBox MB_OK|MB_ICONSTOP "${APP_NAME} requires 64-bit Windows."
    Abort
  ${EndIf}
FunctionEnd

Section "CSI CloudSync (Required)" SecMain
  SectionIn RO

  ; Stop any existing running instance before overwriting files
  nsExec::ExecToLog 'taskkill /F /IM "${APP_EXE}"'
  Pop $0

  SetOutPath "$INSTDIR"
  File /r "${SOURCE_DIR}\*.*"

  ; Create Start Menu shortcuts
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\Uninstall ${APP_NAME}.lnk" "$INSTDIR\Uninstall.exe"

  ; Create Desktop shortcut
  CreateShortcut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0

  ; Associate .csisync portable task files with CSI CloudSync
  WriteRegStr HKCR ".csisync" "" "CSICloudSync.Task"
  WriteRegStr HKCR "CSICloudSync.Task" "" "CSI CloudSync Portable Task"
  WriteRegStr HKCR "CSICloudSync.Task\DefaultIcon" "" "$INSTDIR\${APP_EXE},0"
  WriteRegStr HKCR "CSICloudSync.Task\shell\open\command" "" '"$INSTDIR\${APP_EXE}" --run-file "%1"'

  ; Write Uninstaller & Add/Remove Programs metadata
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0

  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "URLInfoAbout" "${APP_URL}"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE},0"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKLM "${UNINSTALL_REG_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKLM "${UNINSTALL_REG_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINSTALL_REG_KEY}" "NoRepair" 1
  WriteRegDWORD HKLM "${UNINSTALL_REG_KEY}" "EstimatedSize" "$0"
SectionEnd

Section "Uninstall"
  SetRegView 64

  ; Stop running app cleanly before removing files
  nsExec::ExecToLog 'taskkill /F /IM "${APP_EXE}"'
  Pop $0

  ; Remove shortcuts
  Delete "$DESKTOP\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\Uninstall ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"

  ; Remove optional Startup entry if created
  Delete "$APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\CSI-CloudSync.vbs"

  ; Remove .csisync association and Add/Remove Programs registration
  DeleteRegKey HKCR ".csisync"
  DeleteRegKey HKCR "CSICloudSync.Task"
  DeleteRegKey HKLM "${UNINSTALL_REG_KEY}"

  ; Remove installed files (user backups/settings in %LOCALAPPDATA%\CSI-CloudSync are preserved)
  RMDir /r "$INSTDIR"
SectionEnd
