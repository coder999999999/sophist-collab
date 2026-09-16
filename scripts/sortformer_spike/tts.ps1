# Render each line of a turns file to its own WAV with a Windows OneCore voice.
#
# System.Speech (SAPI desktop) only exposes David + Zira on a stock Windows 11
# install, so a third distinct speaker needs the WinRT OneCore synthesizer,
# which also has Mark. All three speakers go through the same WinRT engine so
# channel/codec differences do not leak speaker identity.
#
# Usage: powershell -ExecutionPolicy Bypass -File tts.ps1 -Turns turns.tsv -OutDir out
# turns.tsv lines: <index>\t<voice display name>\t<text>
param(
    [Parameter(Mandatory = $true)][string]$Turns,
    [Parameter(Mandatory = $true)][string]$OutDir
)
$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]

function Await($op, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait() | Out-Null
    return $task.Result
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$voices = @{}
foreach ($v in [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices) { $voices[$v.DisplayName] = $v }

foreach ($line in Get-Content -Encoding UTF8 $Turns) {
    if (-not $line.Trim()) { continue }
    $parts = $line -split "`t", 3
    $idx = $parts[0]; $voiceName = $parts[1]; $text = $parts[2]
    if (-not $voices.ContainsKey($voiceName)) {
        throw "Voice '$voiceName' not installed. Installed: $($voices.Keys -join ', ')"
    }
    $synth.Voice = $voices[$voiceName]
    $stream = Await ($synth.SynthesizeTextToStreamAsync($text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
    $reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
    $size = [uint32]$stream.Size
    $null = Await ($reader.LoadAsync($size)) ([uint32])
    $bytes = New-Object byte[] $size
    $reader.ReadBytes($bytes)
    [System.IO.File]::WriteAllBytes((Join-Path $OutDir "$idx.wav"), $bytes)
    $reader.Dispose(); $stream.Dispose()
}
Write-Output "rendered to $OutDir"
