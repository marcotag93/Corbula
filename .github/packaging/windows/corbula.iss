; Corbula Windows Setup Installer (Inno Setup 6)
; Compiles the PyInstaller onedir payload (dist\Corbula\) into an installer
; that defaults to a per-user install (no UAC required), preserves user data
; under %USERPROFILE%\.corbula on upgrade/uninstall, and refuses to force-kill
; a running instance (protecting any mounted WinFsp drive).

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\..\..\dist\Corbula"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\..\..\dist"
#endif

[Setup]
AppId={{B4A8D3C2-7F1E-4A92-9C6E-8E2D5A1F4B73}
AppName=Corbula
AppVersion={#MyAppVersion}
AppVerName=Corbula {#MyAppVersion}
AppPublisher=Marco Tagliaferri
AppPublisherURL=https://github.com/marcotag93/Corbula
AppSupportURL=https://github.com/marcotag93/Corbula/issues
DefaultDirName={autopf}\Corbula
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\corbula.ico
UninstallDisplayIcon={app}\Corbula.exe
UninstallDisplayName=Corbula
OutputDir={#MyOutputDir}
OutputBaseFilename=Corbula-{#MyAppVersion}-windows-x64-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=Corbula.exe
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Corbula"; Filename: "{app}\Corbula.exe"
Name: "{autodesktop}\Corbula"; Filename: "{app}\Corbula.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Corbula.exe"; Description: "{cm:LaunchProgram,Corbula}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Corbula.exe"; Flags: nowait postinstall; Check: ShouldRelaunchAfterSilent

[Code]
const
  GENERIC_READ = $80000000;
  GENERIC_WRITE = $40000000;
  OPEN_EXISTING = 3;
  INVALID_HANDLE_VALUE = $FFFFFFFF;
  ERROR_SHARING_VIOLATION = 32;
  SYNCHRONIZE = $00100000;
  WAIT_PID_TIMEOUT_MS = 15000;
  WAIT_TIMEOUT = $00000102;

function CreateFileW(
  lpFileName: string;
  dwDesiredAccess: Cardinal;
  dwShareMode: Cardinal;
  lpSecurityAttributes: Cardinal;
  dwCreationDisposition: Cardinal;
  dwFlagsAndAttributes: Cardinal;
  hTemplateFile: THandle
): THandle; external 'CreateFileW@kernel32.dll stdcall';

function OpenProcess(
  dwDesiredAccess: Cardinal;
  bInheritHandle: BOOL;
  dwProcessId: Cardinal
): THandle; external 'OpenProcess@kernel32.dll stdcall';

function WaitForSingleObject(
  hHandle: THandle;
  dwMilliseconds: Cardinal
): Cardinal; external 'WaitForSingleObject@kernel32.dll stdcall';

function CloseHandle(hObject: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function ShouldRelaunchAfterSilent: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:CORBULA_RELAUNCH|0}') = '1');
end;

function WaitForExitingCorbulaPid: Boolean;
var
  PidStr: string;
  PidVal: Integer;
  ProcHandle: THandle;
  WaitRes: Cardinal;
begin
  Result := True;
  PidStr := Trim(ExpandConstant('{param:CORBULA_WAIT_PID|}'));
  if PidStr = '' then
    Exit;
  PidVal := StrToIntDef(PidStr, 0);
  if PidVal <= 0 then
    Exit;
  ProcHandle := OpenProcess(SYNCHRONIZE, False, Cardinal(PidVal));
  if ProcHandle <> 0 then
  begin
    try
      WaitRes := WaitForSingleObject(ProcHandle, WAIT_PID_TIMEOUT_MS);
      if WaitRes = WAIT_TIMEOUT then
      begin
        Log('Timed out waiting for exiting Corbula PID ' + PidStr + '.');
        Result := False;
      end;
    finally
      CloseHandle(ProcHandle);
    end;
  end;
end;

function IsCorbulaRunning: Boolean;
var
  DataDir: string;
  PidPath: string;
  Handle: THandle;
begin
  Result := False;
  PidPath := Trim(ExpandConstant('{param:CORBULA_PID_FILE|}'));
  if PidPath = '' then
  begin
    DataDir := GetEnv('CORBULA_DATA_DIR');
    if DataDir = '' then
      DataDir := AddBackslash(GetEnv('USERPROFILE')) + '.corbula';
    PidPath := AddBackslash(DataDir) + 'corbula.pid';
  end;
  if not FileExists(PidPath) then
    Exit;
  // Opening corbula.pid with dwShareMode = 0 fails with ERROR_SHARING_VIOLATION
  // only while a live Corbula process holds its OS lock handle open.
  Handle := CreateFileW(
    PidPath,
    GENERIC_READ or GENERIC_WRITE,
    0,
    0,
    OPEN_EXISTING,
    FILE_ATTRIBUTE_NORMAL,
    0
  );
  if Handle = INVALID_HANDLE_VALUE then
    Result := (DLLGetLastError = ERROR_SHARING_VIOLATION)
  else
    CloseHandle(Handle);
end;

function EnsureCorbulaClosed(Action: string; Silent: Boolean): Boolean;
var
  Choice: Integer;
begin
  while IsCorbulaRunning do
  begin
    if Silent then
    begin
      Log('Corbula is running; aborting silent ' + Action + ' without force-killing.');
      Result := False;
      Exit;
    end;
    Choice := MsgBox(
      'Corbula is currently running.' + #13#10 + #13#10 +
      'Please quit it cleanly via File -> Quit or the system tray Quit menu ' +
      '(so any mounted drive unmounts safely), then click Retry to continue ' + Action + '.',
      mbConfirmation,
      MB_RETRYCANCEL
    );
    if Choice = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
  Result := True;
end;

function InitializeSetup(): Boolean;
var
  Attempts: Integer;
begin
  if not WaitForExitingCorbulaPid then
  begin
    if WizardSilent then
    begin
      Log('Previous Corbula process did not exit in time; aborting silent update.');
      Result := False;
      Exit;
    end;
  end;
  // Brief settle retry only when invoked by Corbula's own post-quit handoff;
  // never force-kills a running process.
  if WizardSilent and (Trim(ExpandConstant('{param:CORBULA_WAIT_PID|}')) <> '') then
  begin
    Attempts := 0;
    while IsCorbulaRunning and (Attempts < 50) do
    begin
      Sleep(200);
      Attempts := Attempts + 1;
    end;
  end;
  Result := EnsureCorbulaClosed('installation', WizardSilent);
end;

function InitializeUninstall(): Boolean;
begin
  Result := EnsureCorbulaClosed('uninstallation', UninstallSilent);
end;
