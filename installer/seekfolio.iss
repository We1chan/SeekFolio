#ifndef AppBundle
  #error AppBundle must name the validated PyInstaller one-directory bundle.
#endif
#ifndef AppVersion
  #define AppVersion "0.2.0.dev1"
#endif
#ifndef AppIdentity
  #define AppIdentity "SeekFolio-B6079F79-F02B-4D42-8C52-5F7F8B0B06EA"
#endif
#ifndef StartupValueName
  #define StartupValueName "SeekFolio"
#endif

[Setup]
AppId={#AppIdentity}
AppName=SeekFolio
AppVersion={#AppVersion}
AppPublisher=SeekFolio
DefaultDirName={localappdata}\Programs\SeekFolio
DefaultGroupName=SeekFolio
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\SeekFolio.exe
#ifdef AppIcon
SetupIconFile={#AppIcon}
#endif
OutputBaseFilename=SeekFolio-{#AppVersion}-Setup
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: unchecked

[Files]
Source: "{#AppBundle}\*"; DestDir: "{app}"; Excludes: "SeekFolioTester.exe"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "install.marker"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\SeekFolio"; Filename: "{app}\SeekFolio.exe"
Name: "{autodesktop}\SeekFolio"; Filename: "{app}\SeekFolio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SeekFolio.exe"; Description: "启动 SeekFolio"; Flags: nowait postinstall skipifsilent

[Code]
const
  InvalidFileAttributes = $FFFFFFFF;
  ReparsePoint = $400;
  ExpectedMarker = 'SeekFolio installer B6079F79-F02B-4D42-8C52-5F7F8B0B06EA';

type
  TFileInformation = record
    Attributes: Cardinal;
    CreationLow, CreationHigh: Cardinal;
    AccessLow, AccessHigh: Cardinal;
    WriteLow, WriteHigh: Cardinal;
    Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow: Cardinal;
  end;

function GetFileAttributesW(const FileName: String): Cardinal;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function OpenForAttributes(const FileName: String; Access, Sharing: Cardinal;
  Security: Cardinal; Disposition, Flags: Cardinal; Template: THandle): THandle;
  external 'CreateFileW@kernel32.dll stdcall';

function GetFileInformationByHandle(FileHandle: THandle; var Info: TFileInformation): Boolean;
  external 'GetFileInformationByHandle@kernel32.dll stdcall';

function CloseHandle(FileHandle: THandle): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function NormalPath(const Value: String): String;
begin
  Result := RemoveBackslashUnlessRoot(ExpandFileName(Value));
end;

function IsSameOrChild(const Child, Parent: String): Boolean;
var
  A, B: String;
begin
  A := NormalPath(Child);
  B := NormalPath(Parent);
  Result := (CompareText(A, B) = 0) or
    (Pos(Lowercase(AddBackslash(B)), Lowercase(AddBackslash(A))) = 1);
end;

function HasEntries(const Directory: String): Boolean;
var
  FindRec: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Directory) + '*', FindRec) then begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then begin
          Result := True;
          Exit;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

function HasUnsafeFileLinks(const FileName: String): Boolean;
var
  Handle: THandle;
  Info: TFileInformation;
begin
  Result := True;
  Handle := OpenForAttributes(FileName, $80, 7, 0, 3, $80, 0);
  if Handle = THandle(-1) then Exit;
  try
    if GetFileInformationByHandle(Handle, Info) then
      Result := Info.Links <> 1;
  finally
    CloseHandle(Handle);
  end;
end;

function ContainsUnsafeEntry(const Directory: String; Depth: Integer): Boolean;
var
  FindRec: TFindRec;
  Child: String;
begin
  Result := False;
  if Depth > 128 then begin
    Result := True;
    Exit;
  end;
  if FindFirst(AddBackslash(Directory) + '*', FindRec) then begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then begin
          if (FindRec.Attributes and ReparsePoint) <> 0 then begin
            Result := True;
            Exit;
          end;
          if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then begin
            Child := AddBackslash(Directory) + FindRec.Name;
            if ContainsUnsafeEntry(Child, Depth + 1) then begin
              Result := True;
              Exit;
            end;
          end else if HasUnsafeFileLinks(AddBackslash(Directory) + FindRec.Name) then begin
            Result := True;
            Exit;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

function IsRegisteredUpgrade(const Directory: String): Boolean;
var
  Installed: String;
  Marker: AnsiString;
begin
  Result := RegQueryStringValue(HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#AppIdentity}_is1',
    'InstallLocation', Installed) and
    (CompareText(NormalPath(Installed), NormalPath(Directory)) = 0) and
    LoadStringFromFile(AddBackslash(Directory) + 'install.marker', Marker) and
    (Trim(String(Marker)) = ExpectedMarker);
end;

function SafeInstallLocation(const Directory: String): String;
var
  Target, Current, Parent, OldLibrary, NewLibrary: String;
  Attributes: Cardinal;
begin
  Result := '';
  Target := NormalPath(Directory);
  OldLibrary := ExpandConstant('{localappdata}\FileMind');
  NewLibrary := ExpandConstant('{localappdata}\SeekFolio');
  if IsSameOrChild(Target, OldLibrary) or IsSameOrChild(OldLibrary, Target) or
     IsSameOrChild(Target, NewLibrary) or IsSameOrChild(NewLibrary, Target) then begin
    Result := '安装目录不能与 SeekFolio 或 FileMind 的资料库重叠。';
    Exit;
  end;
  Current := Target;
  while Current <> '' do begin
    Attributes := GetFileAttributesW(Current);
    if (Attributes <> InvalidFileAttributes) and ((Attributes and ReparsePoint) <> 0) then begin
      Result := '安装路径不能包含链接或重解析点。';
      Exit;
    end;
    if FileExists(AddBackslash(Current) + 'seekfolio.sqlite3') or
       FileExists(AddBackslash(Current) + 'filemind.sqlite3') then begin
      Result := '安装路径不能位于已有资料库之内。';
      Exit;
    end;
    Parent := ExtractFileDir(Current);
    if (Parent = '') or (CompareText(Parent, Current) = 0) then Break;
    Current := Parent;
  end;
  if DirExists(Target) and HasEntries(Target) and not IsRegisteredUpgrade(Target) then
    Result := '请选择空目录；升级时必须选择已注册的 SeekFolio 安装目录。'
  else if DirExists(Target) and ContainsUnsafeEntry(Target, 0) then
    Result := '安装目录内包含链接或无法检查的文件，请先检查该目录。';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := SafeInstallLocation(ExpandConstant('{app}'));
end;

function InitializeUninstall(): Boolean;
var
  Target, Current, Parent: String;
  Attributes: Cardinal;
begin
  Target := NormalPath(ExpandConstant('{app}'));
  Current := Target;
  Result := True;
  while Current <> '' do begin
    Attributes := GetFileAttributesW(Current);
    if (Attributes <> InvalidFileAttributes) and ((Attributes and ReparsePoint) <> 0) then begin
      Result := False;
      Break;
    end;
    Parent := ExtractFileDir(Current);
    if (Parent = '') or (CompareText(Parent, Current) = 0) then Break;
    Current := Parent;
  end;
  if Result and DirExists(Target) then
    Result := not ContainsUnsafeEntry(Target, 0);
  if not Result and not UninstallSilent then
    MsgBox('卸载目录包含链接或重解析点，请先检查该目录。', mbError, MB_OK);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command, Executable, Quoted, Tail: String;
begin
  if (CurUninstallStep = usPostUninstall) and RegQueryStringValue(HKCU,
      'Software\Microsoft\Windows\CurrentVersion\Run', '{#StartupValueName}', Command) then begin
    Executable := ExpandConstant('{app}\SeekFolio.exe');
    Quoted := '"' + Executable + '"';
    Command := Trim(Command);
    if CompareText(Copy(Command, 1, Length(Quoted)), Quoted) = 0 then
      Tail := Copy(Command, Length(Quoted) + 1, MaxInt)
    else if CompareText(Copy(Command, 1, Length(Executable)), Executable) = 0 then
      Tail := Copy(Command, Length(Executable) + 1, MaxInt)
    else
      Exit;
    if (Tail = '') or (Copy(Tail, 1, 1) = ' ') then
      RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#StartupValueName}');
  end;
end;
