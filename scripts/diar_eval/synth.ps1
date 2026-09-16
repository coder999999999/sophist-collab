# Synthesize one WAV per line with the Windows OneCore voices (WinRT).
#
# Called by make_clip.py; not meant to be run by hand. Must run under
# Windows PowerShell 5.1 (powershell.exe), which can load WinRT types.
# System.Speech only sees two desktop voices (David, Zira); the WinRT
# SpeechSynthesizer also sees Mark, which gives us three distinct speakers.
#
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File synth.ps1 `
#       -LinesJson lines.json -OutDir tts
#
# lines.json: [{"id": "000", "voice": "Microsoft David", "text": "..."}, ...]

param(
    [Parameter(Mandatory = $true)][string]$LinesJson,
    [Parameter(Mandatory = $true)][string]$OutDir
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]

$asTaskGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq "IAsyncOperation``1"
} | Select-Object -First 1

function Wait-WinRT($operation, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($operation))
    $null = $task.Wait(-1)
    return $task.Result
}

$voices = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices
$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$lines = Get-Content -Raw -Encoding UTF8 $LinesJson | ConvertFrom-Json
foreach ($line in $lines) {
    $voice = $voices | Where-Object { $_.DisplayName -eq $line.voice } | Select-Object -First 1
    if ($null -eq $voice) {
        $names = ($voices | ForEach-Object { $_.DisplayName }) -join ", "
        throw "Voice '$($line.voice)' is not installed. Installed: $names. Add voices in Settings > Time & language > Speech."
    }
    $synth.Voice = $voice
    $stream = Wait-WinRT ($synth.SynthesizeTextToStreamAsync($line.text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
    $size = [uint32]$stream.Size
    $reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
    $null = Wait-WinRT ($reader.LoadAsync($size)) ([uint32])
    $bytes = New-Object byte[] $size
    $reader.ReadBytes($bytes)
    [System.IO.File]::WriteAllBytes((Join-Path $OutDir "$($line.id).wav"), $bytes)
    $reader.Dispose()
    $stream.Dispose()
}
Write-Output "synthesized $($lines.Count) lines into $OutDir"
