; Inno Setup 6 installer script for caj2pdf-py (Windows x64)
; Zero document fonts and zero document samples are included.

#ifndef MyAppVersion
  #define MyAppVersion "0.1.5"
#endif

#define MyAppName "caj2pdf-py"
#define MyAppDisplayName "caj2pdf-py (CNKI to PDF)"
#define MyAppPublisher "Boris007"
#define MyAppGuiExe "caj2pdf-gui.exe"
#define MyAppCliExe "caj2pdf-py.exe"

[Setup]
AppId={{B4E7F2A1-8C3D-4E5B-9A12-6F0D8E3C4B71}
AppName={#MyAppDisplayName}
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}
VersionInfoTextVersion={#MyAppVersion}
VersionInfoProductVersion={#MyAppVersion}
VersionInfoProductTextVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\LICENSE
OutputDir=..\dist
OutputBaseFilename={#MyAppName}-{#MyAppVersion}-win64-setup
SetupIconFile=caj2pdf.ico
UninstallDisplayName={#MyAppDisplayName}
UninstallDisplayIcon={app}\{#MyAppGuiExe}
; Do not inherit v0.1.0's recursive {app} deletion rule on in-place upgrades.
UninstallLogMode=overwrite
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"
Name: "addtopath"; Description: "Add {#MyAppCliExe} directory to &PATH (for PowerShell / CMD)"; GroupDescription: "Command-line integration:"; Flags: unchecked

[Files]
Source: "..\dist\{#MyAppName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\docs\USER_GUIDE.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppGuiExe}"; WorkingDir: "{app}"; Comment: "Launch caj2pdf-py desktop application"
Name: "{group}\{#MyAppName} (Browser Server)"; Filename: "{app}\{#MyAppCliExe}"; Parameters: "web"; WorkingDir: "{app}"; Comment: "Start local browser interface on http://127.0.0.1:8765"
Name: "{group}\User Guide"; Filename: "{app}\USER_GUIDE.md"; Comment: "Open caj2pdf-py user guide"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppGuiExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppGuiExe}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
const
  InstallStateKey = 'Software\Boris007\{#MyAppName}';

function EnvRootKey: Integer;
begin
  if IsAdminInstallMode then
    Result := HKEY_LOCAL_MACHINE
  else
    Result := HKEY_CURRENT_USER;
end;

function EnvSubKey: string;
begin
  if IsAdminInstallMode then
    Result := 'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'
  else
    Result := 'Environment';
end;

function HasPathEntry(const PathValue, Entry: string): Boolean;
begin
  Result := Pos(';' + Lowercase(Entry) + ';', ';' + Lowercase(PathValue) + ';') > 0;
end;

procedure AddDirToPath(const Dir: string);
var
  CurrentPath: string;
begin
  if not RegQueryStringValue(EnvRootKey, EnvSubKey, 'Path', CurrentPath) then
    CurrentPath := '';
  if HasPathEntry(CurrentPath, Dir) then
    Exit;
  if (Length(CurrentPath) > 0) and (CurrentPath[Length(CurrentPath)] <> ';') then
    CurrentPath := CurrentPath + ';';
  if RegWriteExpandStringValue(EnvRootKey, EnvSubKey, 'Path', CurrentPath + Dir) then
    RegWriteStringValue(EnvRootKey, InstallStateKey, 'ManagedPath', Dir);
end;

procedure RemoveDirFromPath(const Dir: string);
var
  CurrentPath, ManagedPath: string;
  EntryStart: Integer;
begin
  if not RegQueryStringValue(EnvRootKey, InstallStateKey, 'ManagedPath', ManagedPath) then
    Exit;
  if CompareText(Dir, ManagedPath) <> 0 then
    Exit;
  if not RegQueryStringValue(EnvRootKey, EnvSubKey, 'Path', CurrentPath) then
    Exit;
  EntryStart := Pos(';' + Lowercase(Dir) + ';', ';' + Lowercase(CurrentPath) + ';');
  if EntryStart > 0 then
  begin
    if EntryStart > 1 then
      Delete(CurrentPath, EntryStart - 1, Length(Dir) + 1)
    else
      Delete(CurrentPath, 1, Length(Dir) + 1);
    if not RegWriteExpandStringValue(EnvRootKey, EnvSubKey, 'Path', CurrentPath) then
      Exit;
  end;
  RegDeleteValue(EnvRootKey, InstallStateKey, 'ManagedPath');
  RegDeleteKeyIfEmpty(EnvRootKey, InstallStateKey);
end;

function HasCmdSwitch(const Name: string): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
  begin
    if CompareText(ParamStr(I), Name) = 0 then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('addtopath') then
    AddDirToPath(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: string;
  ShouldPurge: Boolean;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    RemoveDirFromPath(ExpandConstant('{app}'));
    DataDir := ExpandConstant('{localappdata}\{#MyAppName}');
    if DirExists(DataDir) then
    begin
      if HasCmdSwitch('/PURGEDATA') then
        ShouldPurge := True
      else if UninstallSilent then
        ShouldPurge := False
      else
        ShouldPurge :=
          MsgBox(
            'Also remove local batch queue database, uploaded files and saved settings in: ' +
            DataDir + '?',
            mbConfirmation,
            MB_YESNO or MB_DEFBUTTON2
          ) = IDYES;
      if ShouldPurge then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;
