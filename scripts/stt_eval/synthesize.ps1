# Synthesize one 16 kHz / 16-bit / mono WAV per manifest row using the
# built-in Windows SAPI voices (System.Speech). Called by build_eval_set.py;
# you normally don't run this directly.
#
# Manifest: UTF-8 TSV, no header. Columns: voice <TAB> rate <TAB> out_path <TAB> text
#   voice    - SAPI voice name, e.g. "Microsoft Zira Desktop"
#   rate     - integer -10..10 (0 = normal speed)
#   out_path - absolute path of the WAV to write
#   text     - sentence to speak
param(
    [Parameter(Mandatory = $true)][string]$Manifest
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech

$installed = @{}
$probe = New-Object System.Speech.Synthesis.SpeechSynthesizer
foreach ($v in $probe.GetInstalledVoices()) { $installed[$v.VoiceInfo.Name] = $true }
$probe.Dispose()

$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
    16000,
    [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono
)

$rows = Get-Content -LiteralPath $Manifest -Encoding UTF8
$count = 0
foreach ($row in $rows) {
    if ([string]::IsNullOrWhiteSpace($row)) { continue }
    $cols = $row -split "`t", 4
    $voice = $cols[0]; $rate = [int]$cols[1]; $out = $cols[2]; $text = $cols[3]
    if (-not $installed.ContainsKey($voice)) {
        throw "SAPI voice '$voice' is not installed. Installed: $($installed.Keys -join ', ')"
    }
    $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
    try {
        $synth.SelectVoice($voice)
        $synth.Rate = $rate
        $synth.SetOutputToWaveFile($out, $format)
        $synth.Speak($text)
    }
    finally {
        $synth.Dispose()
    }
    $count++
}
Write-Output "synthesized $count clips"
