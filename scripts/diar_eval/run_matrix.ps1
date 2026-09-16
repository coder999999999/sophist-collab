# Run the diarization eval matrix from docs/diar-eval.md, one config per
# process (GPU fully released between runs). Run from the repo root:
#
#   powershell -ExecutionPolicy Bypass -File scripts/diar_eval/run_matrix.ps1
#   powershell -ExecutionPolicy Bypass -File scripts/diar_eval/run_matrix.ps1 -Only community
#
# Baseline (pyannote 3.4 + the pre-upgrade code) is run separately; see
# docs/diar-eval.md "Reproducing".

param([ValidateSet("all", "legacy", "community", "sweep")][string]$Only = "all")

$ErrorActionPreference = "Continue"
$env:PYTHONIOENCODING = "utf-8"
$P31 = "pyannote/speaker-diarization-3.1"
$C1 = "pyannote/speaker-diarization-community-1"

function Invoke-Eval([string[]]$EvalArgs) {
    Write-Host ">>> run_eval.py $($EvalArgs -join ' ')"
    & uv run --no-sync python scripts/diar_eval/run_eval.py @EvalArgs
}

if ($Only -in @("all", "legacy")) {
    foreach ($chunking in @("vad", "random")) {
        Invoke-Eval @("--label", "branch 3.1 exclusive", "--pipeline", $P31, "--chunking", $chunking)
        Invoke-Eval @("--label", "branch 3.1 full", "--pipeline", $P31, "--no-exclusive", "--chunking", $chunking)
    }
    Invoke-Eval @("--label", "branch 3.1 exclusive, standalone embedder", "--pipeline", $P31, "--standalone-embedder")
}
if ($Only -in @("all", "community")) {
    foreach ($chunking in @("vad", "random")) {
        Invoke-Eval @("--label", "branch community-1 exclusive", "--pipeline", $C1, "--chunking", $chunking)
        Invoke-Eval @("--label", "branch community-1 full", "--pipeline", $C1, "--no-exclusive", "--chunking", $chunking)
    }
    Invoke-Eval @("--label", "branch community-1 exclusive, standalone embedder", "--pipeline", $C1, "--standalone-embedder")
}
if ($Only -in @("all", "sweep")) {
    $pipe = if ($env:DIAR_SWEEP_PIPELINE) { $env:DIAR_SWEEP_PIPELINE } else { $C1 }
    foreach ($pair in @(@("0.3", "0.3"), @("0.8", "0.3"), @("0.5", "0.6"), @("0.5", "1.0"))) {
        Invoke-Eval @("--label", "sweep min_seg=$($pair[0]) merge_gap=$($pair[1])", "--pipeline", $pipe, "--min-seg", $pair[0], "--merge-gap", $pair[1])
    }
}
uv run --no-sync python scripts/diar_eval/run_eval.py --table
