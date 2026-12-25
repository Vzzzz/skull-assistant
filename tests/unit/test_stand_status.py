import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/stand/skull-stand.sh"


def write_executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def stand_fixture(tmp_path, wsl_resolver_rc=0):
    home = tmp_path / "home"
    canonical = tmp_path / "canonical/.skull-maintenance"
    local = home / ".skull-maintenance"
    home.mkdir()
    write_executable(tmp_path / "deploy/systemd/maint_flag.sh", f"""#!/usr/bin/env bash
: > '{tmp_path}/host_resolver.called'
exit 99
""")
    write_executable(tmp_path / "bin/wsl.exe", rf"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> '{tmp_path}/wsl.log'
case "$*" in
  *maint_flag.sh*)
    if [ "$WSL_RESOLVER_RC" -ne 0 ]; then exit "$WSL_RESOLVER_RC"; fi
    printf '%s\\n' "$WSL_CANONICAL"
    ;;
  *test\ -e*)
    [ -e "$WSL_CANONICAL" ]
    exit $?
    ;;
esac
exit 0
""")
    write_executable(tmp_path / "bin/powershell.exe", """#!/usr/bin/env bash
printf 'OUT|Realtek Speakers\nIN|Realtek Microphone\n'
""")
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "HOME": str(home),
        "DISTRO": "test",
        "WSL_CANONICAL": str(canonical),
        "WSL_RESOLVER_RC": str(wsl_resolver_rc),
    }
    return home, canonical, local, env


def run_stand(tmp_path, env, mode="status"):
    return subprocess.run(
        ["bash", str(SCRIPT), mode], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=5,
    )


def test_canonical_absent_overrides_present_wsl_local_file(tmp_path):
    _, canonical, local, env = stand_fixture(tmp_path)
    local.write_text("local only", encoding="utf-8")
    result = run_stand(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == "флаг сервисного режима: нет"


def test_canonical_present_reports_service_mode_even_with_local_file(tmp_path):
    _, canonical, local, env = stand_fixture(tmp_path)
    canonical.parent.mkdir(parents=True)
    canonical.write_text("canonical", encoding="utf-8")
    local.write_text("local", encoding="utf-8")
    result = run_stand(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == "флаг сервисного режима: ЕСТЬ (сервисы не стартуют)"


def test_resolver_failure_is_not_reported_as_absent(tmp_path):
    _, _, local, env = stand_fixture(tmp_path, wsl_resolver_rc=1)
    local.write_text("local", encoding="utf-8")
    result = run_stand(tmp_path, env)
    assert result.returncode != 0
    assert "ошибка резолвера" in result.stderr
    assert "maint_flag.sh" in result.stderr
    assert "флаг сервисного режима: нет" not in result.stdout
    assert not (tmp_path / "host_resolver.called").exists()
    assert "maint_flag.sh" in (tmp_path / "wsl.log").read_text(encoding="utf-8")
    assert "check-sound" not in (tmp_path / "wsl.log").read_text(encoding="utf-8")


def test_status_uses_wsl_resolver_and_test_even_if_host_resolver_fails(tmp_path):
    _, _, local, env = stand_fixture(tmp_path)
    local.write_text("local only", encoding="utf-8")
    result = run_stand(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == "флаг сервисного режима: нет"
    assert not (tmp_path / "host_resolver.called").exists()
    log = (tmp_path / "wsl.log").read_text(encoding="utf-8")
    assert "maint_flag.sh" in log and "test -e" in log


def test_service_and_normal_keep_windows_home_flag_semantics(tmp_path):
    _, canonical, local, env = stand_fixture(tmp_path)
    canonical.parent.mkdir(parents=True)
    canonical.write_text("do not change", encoding="utf-8")

    service = run_stand(tmp_path, env, "service")
    assert service.returncode == 0, service.stderr
    assert local.is_file()
    assert canonical.read_text(encoding="utf-8") == "do not change"

    normal = run_stand(tmp_path, env, "normal")
    assert normal.returncode == 0, normal.stderr
    assert not local.exists()
    assert canonical.read_text(encoding="utf-8") == "do not change"
