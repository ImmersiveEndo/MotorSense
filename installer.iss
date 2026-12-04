; MotorSense installer (Inno Setup 6). Built by build.py, which passes:
;   /DAppVersion=...  /DArch=x64|arm64  /DSrcDir=<PyInstaller one-folder output>  /DOutDir=...  /DIconFile=...
;
; Installs per user (no administrator rights needed) to
; %LOCALAPPDATA%\Programs\MotorSense. Recorded data lives separately in
; %LOCALAPPDATA%\MotorSense, so upgrades never touch it.

#define AppName "MotorSense"
#define AppExe "MotorSense.exe"

[Setup]
; Never change AppId: it's how Windows recognises upgrades of the same app.
AppId={{35AC0C7F-F637-4270-88AD-B031BD34535C}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Adit Sood
AppCopyright=Copyright 2026 Adit Sood
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\{#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
#if Arch == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
; x64compatible also lets the x64 build install on Windows on ARM (it runs under emulation).
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#endif
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename={#AppName}-Setup-{#AppVersion}-{#Arch}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Close a running copy before installing over it (matches the app's single-instance mutex).
AppMutex=Local\{#AppName}-single-instance
CloseApplications=yes

[Messages]
WelcomeLabel2=This will install [name/ver] on your computer.%n%n[name] runs quietly in the system tray and learns how you normally use your mouse and touchpad, so it can point out sustained changes over time. Everything it records stays on this computer.%n%nIt is not a medical device and cannot diagnose any condition.

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "{#SrcDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[InstallDelete]
; Remove files from older versions' bundles before copying the new ones.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{userprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; Start with Windows is on by default (the app also re-applies it on every launch, see
; config.sync_startup) unless the user turned it off in MotorSense's Settings.
; /NOSTARTUP=1 skips it (used by build.py --test). Same value as config.startup_command().
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExe}"""; Check: WantStartup

[Run]
Filename: "{app}\{#AppExe}"; Description: "Start {#AppName} now"; Flags: nowait postinstall; Check: not IsTestInstall

[Code]
function IsTestInstall: Boolean;
begin
  Result := ExpandConstant('{param:NOSTARTUP|0}') <> '0';
end;

function WantStartup: Boolean;
var
  Settings: AnsiString;
begin
  Result := not IsTestInstall;
  // When updating, respect an earlier "off" from the app's Settings.
  if Result and LoadStringFromFile(ExpandConstant('{localappdata}\{#AppName}\settings.json'), Settings) then
    Result := Pos('"start_with_windows": false', Settings) = 0;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir, RunCmd: String;
begin
  if CurUninstallStep = usUninstall then
    // Remove the start-up entry, but only if it points at this copy, so uninstalling a test
    // install doesn't remove the real one's.
    if RegQueryStringValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppName}', RunCmd) then
      if Pos(Lowercase(ExpandConstant('{app}')), Lowercase(RunCmd)) > 0 then
        RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppName}');
  // Notification sender and motorsense: link registered by the app (notifier.py), again only
  // if they belong to this copy.
  if CurUninstallStep = usUninstall then
    if RegQueryStringValue(HKEY_CURRENT_USER, 'Software\Classes\motorsense\shell\open\command', '', RunCmd) then
      if Pos(Lowercase(ExpandConstant('{app}')), Lowercase(RunCmd)) > 0 then
      begin
        RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Classes\AppUserModelId\{#AppName}');
        RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Classes\motorsense');
      end;
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\{#AppName}');
    if DirExists(DataDir) then
      // Default is No, so silent uninstalls keep the data.
      if MsgBox('Also delete everything {#AppName} recorded on this computer (movement data, flags and your reviews)?' + #13#10#13#10 +
                'Choose No to keep it, for example if you plan to reinstall.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
