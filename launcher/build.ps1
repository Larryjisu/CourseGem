# Build the launcher from the repository root on 64-bit Windows.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$source = Join-Path $PSScriptRoot "Program.cs"
$target = Join-Path $root "HUFS_Curator.exe"
& $compiler /nologo /target:winexe /optimize+ /codepage:65001 /reference:System.Windows.Forms.dll "/win32icon:$root\assets\coursegem.ico" "/out:$target" $source
if ($LASTEXITCODE -ne 0) { throw "Could not compile the Windows launcher." }
