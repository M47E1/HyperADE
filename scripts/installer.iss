#ifndef AppVersion
  #define AppVersion "1.0.1"
#endif
#ifndef Variant
  #define Variant "Full"
#endif
#if Variant != "Full" && Variant != "Lite"
  #error Variant must be Full or Lite
#endif
#ifndef SourceDir
  #if Variant == "Full"
    #define SourceDir "..\dist\HyperADE-win-x64-full"
  #else
    #define SourceDir "..\dist\HyperADE-win-x64"
  #endif
#endif

[Setup]
AppId={{8D6E4C1B-5F2A-4D7E-9A3C-7B1E2F4A90C1}
AppName=HyperADE
AppVersion={#AppVersion}
AppPublisher=HyperADE
DefaultDirName={localappdata}\Programs\HyperADE
DefaultGroupName=HyperADE
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
AppMutex=Local\HyperADE.DesktopShell.Main
CloseApplications=no
RestartApplications=no
OutputDir=..\dist\installer
OutputBaseFilename=HyperADE-{#AppVersion}-win-x64-{#Variant}-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\HyperADEShell.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:AdditionalIcons}"

[CustomMessages]
english.DesktopIcon=Create a desktop shortcut
english.AutoStart=Start silently in the tray when I sign in
english.VariantConflict=This folder contains a different or incomplete HyperADE variant. Uninstall it first; Setup will not overwrite it.

[Files]
Source: "{#SourceDir}\HyperADEShell.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "HyperADEShell.exe"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\HyperADE"; Filename: "{app}\HyperADEShell.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\HyperADE"; Filename: "{app}\HyperADEShell.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "HyperADE.DesktopShell"; ValueData: """{app}\HyperADEShell.exe"" --port 18089 --silent"; Flags: uninsdeletevalue; Tasks: autostart; Check: ShouldCreateAutostart

[Run]
Filename: "{app}\HyperADEShell.exe"; Description: "{cm:LaunchProgram,HyperADE}"; Flags: nowait postinstall skipifsilent

[Code]
function ShouldCreateAutostart(): Boolean;
begin
  { Retain explicit port choices and an entry owned by another installation. }
  Result := not RegValueExists(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'HyperADE.DesktopShell');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target: String;
  HasPython, HasRuntime, HasApplication: Boolean;
begin
  Result := '';
  Target := AddBackslash(ExpandConstant('{app}'));
  HasPython := FileExists(Target + 'python\python.exe');
  HasRuntime := FileExists(Target + 'coreclr.dll');
  HasApplication := FileExists(Target + 'HyperADEShell.exe') or
    FileExists(Target + 'unins000.exe') or DirExists(Target + 'hub') or
    HasRuntime or DirExists(Target + 'python');
  if not HasApplication then
    Exit;

  { Keep the existing AppId so same-variant upgrades reuse the uninstall log. }
#if Variant == "Full"
  if not (HasPython and HasRuntime) then
#else
  if HasRuntime or HasPython or DirExists(Target + 'python') then
#endif
    Result := CustomMessage('VariantConflict');
end;
