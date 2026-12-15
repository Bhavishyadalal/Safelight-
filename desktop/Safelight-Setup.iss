#define AppName "Safelight"
#define AppVersion "4.4.0"
#define AppPublisher "Bhavishya Dalal"
#define AppExeName "Safelight.exe"

[Setup]
AppId={{A6A7EBC4-65C2-4E8B-9B5D-4E6F5F4A4404}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\Safelight
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=dist-installer
OutputBaseFilename=Safelight-4.4.0-Setup-x64
ArchitecturesInstallIn64BitMode=x64
ArchitecturesAllowed=x64
PrivilegesRequired=admin
WizardStyle=modern
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2
SolidCompression=yes
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "dist\Safelight\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Safelight"; Filename: "{app}\{#AppExeName}"
Name: "{autodesktop}\Safelight"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch Safelight"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
; User data in %LOCALAPPDATA%\Safelight is intentionally preserved on uninstall.
