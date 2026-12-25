import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest


REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
SCRIPT = Path(__file__).resolve().parents[2] / "research/bench/wasapi_loopback.ps1"

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="native Windows PowerShell is required")


def windows_path(path):
    path = Path(path)
    if os.name == "nt":
        return str(path)
    match = re.match(r"^/mnt/([a-zA-Z])/(.*)$", path.as_posix())
    if not match:
        raise ValueError(f"not a Windows-mounted path: {path}")
    return match.group(1).upper() + ":\\" + match.group(2).replace("/", "\\")


def wsl_path(path):
    if os.name == "nt":
        return Path(path)
    match = re.match(r"^([a-zA-Z]):[\\/](.*)$", path)
    if not match:
        raise ValueError(f"not a Windows path: {path}")
    return Path("/mnt") / match.group(1).lower() / match.group(2).replace("\\", "/")


def make_workdir():
    if os.name == "nt":
        return Path(tempfile.mkdtemp(prefix="skull-wasapi-guard-"))
    output = REAL_RUN([
        POWERSHELL, "-NoProfile", "-Command", "[Console]::Out.Write([IO.Path]::GetTempPath())",
    ], capture_output=True, check=True, text=True, encoding="utf-8", errors="replace").stdout
    return Path(tempfile.mkdtemp(prefix="skull-wasapi-guard-", dir=wsl_path(output.strip())))


def harness_command(workdir, mode, duration=1):
    return [
        POWERSHELL,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        windows_path(SCRIPT),
        "-Mode",
        mode,
        "-Variant",
        "wsl_smoke",
        "-WorkDir",
        windows_path(workdir),
        "-DurationSec",
        str(duration),
        "-ReadyTimeoutSec",
        "1",
        "-RequestTimeoutSec",
        "1",
        "-PlaybackTimeoutSec",
        "1",
    ]


def hashes(workdir):
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in workdir.iterdir()
        if path.is_file() and path.suffix != ".lock"
    }


def timestamps(workdir, names):
    return {name: (workdir / name).stat().st_mtime_ns for name in names}


def test_competing_capture_conflict_and_completed_idempotency():
    workdir = make_workdir()
    first = None
    try:
        first = REAL_POPEN(
            harness_command(workdir, "GuardSelfTest", duration=5),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        ready = workdir / "guard_selftest_ready.json"
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            if first.poll() is not None:
                stdout, stderr = first.communicate()
                raise AssertionError(f"first capture exited early: {first.returncode}\n{stdout}\n{stderr}")
            time.sleep(0.05)
        assert ready.exists(), "first capture did not publish its owner metadata"
        assert json.loads(ready.read_text(encoding="utf-8"))["owner_pid"] > 0
        before = hashes(workdir)
        before_times = timestamps(workdir, ["wsl_smoke_run.json", "wsl_smoke_capture.wav", "capture_wsl_smoke.lock"])

        second = REAL_RUN(
            harness_command(workdir, "Capture"),
            capture_output=True,
            timeout=12,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert second.returncode == 4, second.stdout + second.stderr
        conflict = json.loads(second.stdout.strip().splitlines()[-1])
        assert conflict["status"] == "conflict"
        assert conflict["error"] == "duplicate_capture"
        assert hashes(workdir) == before
        assert timestamps(workdir, list(before_times)) == before_times
        assert not (workdir / "failed.json").exists()
        assert not (workdir / "failed_wsl_smoke.json").exists()

        stdout, stderr = first.communicate(timeout=15)
        assert first.returncode == 0, stdout + stderr
        first = None
        accepted = workdir / "capture_ok_wsl_smoke.json"
        assert json.loads(accepted.read_text(encoding="utf-8"))["status"] == "done"
        accepted_hashes = hashes(workdir)
        accepted_times = timestamps(workdir, ["capture_ok_wsl_smoke.json", "wsl_smoke_run.json", "wsl_smoke_capture.wav"])

        repeated = REAL_RUN(
            harness_command(workdir, "Capture"),
            capture_output=True,
            timeout=12,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert repeated.returncode == 0, repeated.stdout + repeated.stderr
        assert json.loads(repeated.stdout)["status"] == "done"
        assert hashes(workdir) == accepted_hashes
        assert timestamps(workdir, list(accepted_times)) == accepted_times
    finally:
        if first is not None and first.poll() is None:
            first.kill()
            first.communicate()
        shutil.rmtree(workdir, ignore_errors=True)


def test_stale_playback_files_are_ignored():
    workdir = make_workdir()
    try:
        for stage in ("start", "done"):
            document = {"variant": "wsl_smoke", "run_id": "run-current", "completed": True, "error": None}
            (workdir / f"playback_{stage}_wsl_smoke.json").write_text(json.dumps(document), encoding="utf-8")
        harness = windows_path(SCRIPT).replace("'", "''")
        directory = windows_path(workdir).replace("'", "''")
        command = f"""
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{harness}', [ref]$tokens, [ref]$errors)
if ($errors.Count) {{ throw ($errors | Out-String) }}
$names = @('Read-JsonFile', 'Get-Field', 'Test-PlaybackFileFresh')
$definitions = $ast.FindAll({{ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $names -contains $node.Name }}, $true)
foreach ($definition in $definitions) {{ . ([scriptblock]::Create($definition.Extent.Text)) }}
$requestTime = [datetime]::UtcNow.AddSeconds(-30)
$readyTime = [datetime]::UtcNow.AddSeconds(-20)
$start = '{directory}\\playback_start_wsl_smoke.json'
$done = '{directory}\\playback_done_wsl_smoke.json'
(Get-Item $start).LastWriteTimeUtc = [datetime]::UtcNow.AddSeconds(-60)
$staleStart = Test-PlaybackFileFresh -Path $start -Variant wsl_smoke -RunId run-current -RequestWriteTimeUtc $requestTime -ReadyWriteTimeUtc $readyTime -Stage start
(Get-Item $start).LastWriteTimeUtc = [datetime]::UtcNow
$freshStart = Test-PlaybackFileFresh -Path $start -Variant wsl_smoke -RunId run-current -RequestWriteTimeUtc $requestTime -ReadyWriteTimeUtc $readyTime -Stage start
(Get-Item $done).LastWriteTimeUtc = $readyTime.AddSeconds(-1)
$staleDone = Test-PlaybackFileFresh -Path $done -Variant wsl_smoke -RunId run-current -RequestWriteTimeUtc $requestTime -ReadyWriteTimeUtc $readyTime -Stage done
(Get-Item $done).LastWriteTimeUtc = [datetime]::UtcNow
$freshDone = Test-PlaybackFileFresh -Path $done -Variant wsl_smoke -RunId run-current -RequestWriteTimeUtc $requestTime -ReadyWriteTimeUtc $readyTime -Stage done
$result = @{{ stale_start_accepted = [bool]$staleStart; fresh_start_accepted = [bool]$freshStart; stale_done_accepted = [bool]$staleDone; fresh_done_accepted = [bool]$freshDone }}
[Console]::Out.Write(($result | ConvertTo-Json -Compress))
if ($staleStart -or -not $freshStart -or $staleDone -or -not $freshDone) {{ exit 1 }}
"""
        completed = REAL_RUN(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            timeout=15,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert json.loads(completed.stdout.strip().splitlines()[-1]) == {
            "stale_start_accepted": False,
            "fresh_start_accepted": True,
            "stale_done_accepted": False,
            "fresh_done_accepted": True,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_wait_readiness_active_capture_is_explicit():
    workdir = make_workdir()
    try:
        source = workdir / "source.wav"
        source.write_bytes(b"offline readiness fixture")
        (workdir / "source_ready.json").write_text(json.dumps({
            "ready": True,
            "path": windows_path(source),
            "pcm_sha256": "hash",
        }), encoding="utf-8")
        (workdir / "services_ready.json").write_text(json.dumps({
            "ready": True,
            "current": {
                "skull-capture": {"ActiveState": "active"},
                "skull-tts": {"ActiveState": "inactive"},
            },
        }), encoding="utf-8")
        harness = windows_path(SCRIPT).replace("'", "''")
        directory = windows_path(workdir).replace("'", "''")
        command = f"""
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{harness}', [ref]$tokens, [ref]$errors)
if ($errors.Count) {{ throw ($errors | Out-String) }}
$names = @('Read-JsonFile', 'Get-Field', 'Convert-ToWindowsPath', 'Wait-Readiness')
$definitions = $ast.FindAll({{ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $names -contains $node.Name }}, $true)
foreach ($definition in $definitions) {{ . ([scriptblock]::Create($definition.Extent.Text)) }}
function Wait-File {{ param($Path, $TimeoutSec, $Description) return Get-Item -LiteralPath $Path }}
function Get-WavHashes {{ param($Path) return @{{ FileHash = 'wav-hash'; PcmHash = 'hash' }} }}
$ready = Wait-Readiness -Directory '{directory}' -TimeoutSec 1 -RequiredCaptureState active
$accepted = $ready.SourceHash -eq 'hash'
$inactiveRejected = $false
try {{ Wait-Readiness -Directory '{directory}' -TimeoutSec 1 -RequiredCaptureState inactive }}
catch {{ $inactiveRejected = $_.Exception.Message -like '*skull-capture=inactive*' }}
[Console]::Out.Write((@{{ active_accepted = [bool]$accepted; inactive_rejected = [bool]$inactiveRejected }} | ConvertTo-Json -Compress))
if (-not $accepted -or -not $inactiveRejected) {{ exit 1 }}
"""
        completed = REAL_RUN(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            timeout=15,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert json.loads(completed.stdout.strip().splitlines()[-1]) == {
            "active_accepted": True,
            "inactive_rejected": True,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
