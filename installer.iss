; HYB Clipper - instalador (Inno Setup 6.6 ou mais novo)
[Setup]
AppId={{7F3C2A91-5B8E-4C1D-9A57-48E1C3B6D2F4}
AppName=HYB Clipper
AppVersion=1.6-beta
AppPublisher=HYB
DefaultDirName={autopf}\HYB Clipper
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
WizardStyle=modern dark
DisableWelcomePage=no
DisableProgramGroupPage=yes
DisableReadyPage=yes
CloseApplications=yes
OutputDir=.
OutputBaseFilename=HYBClipper-Setup
Compression=lzma2/max
SolidCompression=yes
UninstallDisplayIcon={app}\HYBClipper.exe

#if FileExists(AddBackslash(SourcePath) + "hyb.ico")
SetupIconFile=hyb.ico
#endif

[Languages]
Name: "ptbr"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na área de trabalho"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\HYBClipper\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

#if FileExists(AddBackslash(SourcePath) + "hyb.ico")
Source: "hyb.ico"; DestDir: "{app}"
#endif

[Icons]
Name: "{autoprograms}\HYB Clipper"; Filename: "{app}\HYBClipper.exe"; IconFilename: "{app}\hyb.ico"
Name: "{autodesktop}\HYB Clipper"; Filename: "{app}\HYBClipper.exe"; Tasks: desktopicon; IconFilename: "{app}\hyb.ico"

[Run]
Filename: "{app}\HYBClipper.exe"; Description: "Abrir o HYB Clipper"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM HYBClipper.exe"; Flags: runhidden; RunOnceId: "fechar"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var R: Integer;
begin
  { fechar o app encerra também o FFmpeg e o motor de áudio (Job Object) }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM HYBClipper.exe', '', SW_HIDE, ewWaitUntilTerminated, R);
  Sleep(1000);
  Result := '';
end;
