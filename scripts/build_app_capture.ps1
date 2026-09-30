# Builds src/sophist/capture/bin/sophist-capture.exe from
# native/app_capture/app_capture.cpp. Needs Visual Studio 2022 or its Build
# Tools with the "Desktop development with C++" workload.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $vswhere)) {
    throw "vswhere.exe not found. Install Visual Studio 2022 Build Tools with the 'Desktop development with C++' workload."
}
$vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vs) { throw "No Visual Studio with C++ tools found. Install the 'Desktop development with C++' workload." }
$vcvars = Join-Path $vs "VC\Auxiliary\Build\vcvars64.bat"
$src = Join-Path $root "native\app_capture\app_capture.cpp"
$outDir = Join-Path $root "src\sophist\capture\bin"
$objDir = Join-Path $env:TEMP "sophist-capture-build"
New-Item -ItemType Directory -Force $outDir, $objDir | Out-Null
$out = Join-Path $outDir "sophist-capture.exe"
$cl = "cl /nologo /std:c++17 /O2 /MT /EHsc /W4 /DUNICODE /D_UNICODE /Brepro " +
      "/Fo`"$objDir\\`" /Fe`"$out`" `"$src`" ole32.lib mmdevapi.lib /link /Brepro"
cmd /c "`"$vcvars`" >nul && $cl"
if ($LASTEXITCODE -ne 0) { throw "Build failed (exit $LASTEXITCODE)." }
Write-Host "Built $out"
