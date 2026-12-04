"""Run the remote scripts inside scripts/deploy.sh (the ``<<'REMOTE_EOF'`` blocks) the way ssh does,
``bash -s -- args`` with the script on stdin, against fake ``docker`` / ``tar`` / ``sha256sum`` that read
and discard stdin like ``docker compose exec -T`` does. Issue #33: such a command used to swallow the
rest of the script, so .env was never updated and the deploy still reported success.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
DEPLOY = next(p for p in (HERE.parent / "deploy.sh", HERE.parents[1] / "scripts" / "deploy.sh") if p.is_file())
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

TAG, OLD = "0.22.4-qq-new0001", "0.22.4-qq-old0001"


def blocks() -> list:
    text = DEPLOY.read_text(encoding="utf-8")
    found = re.findall(r"<<'REMOTE_EOF'\n(.*?)\nREMOTE_EOF\n", text, re.S)
    assert len(found) == 4, "expected preflight, verify, rollback and upgrade scripts"
    return found


def by_marker(marker: str) -> str:
    [script] = [b for b in blocks() if marker in b]
    return script


FAKE_DOCKER = r"""#!/usr/bin/env bash
# Records every call; "compose exec" and "run" read stdin to the end, like the real ones.
echo "docker $*" >> "$CALLS"
case "$*" in
  "compose exec"*) cat >/dev/null; printf '%s\n' "${AGENT_LOG:-5}" ;;
  "run "*) cat >/dev/null  # also create the backup the real container would write
           for a in "$@"; do case "$a" in *:/backups) b="${a%:/backups}" ;; *"tar -czf /backups/"*) f="${a#*/backups/}"; f="${f%% *}" ;; esac; done
           [ -n "${b:-}" ] && [ -n "${f:-}" ] && : > "$b/$f" ;;
  "image inspect -f"*) echo "${PLATFORM:-linux/arm64}" ;;
  "image inspect"*) exit 0 ;;
  "inspect -f {{.State.Status}}"*) echo running ;;
  "inspect -f {{.State.ExitCode}}"*) echo 0 ;;
  "inspect -f {{.Config.Image}}"*) echo "${RUNNING_IMAGE}" ;;
  "compose logs"*) echo "[lingmou-qqbot] synced managed files from image ${SYNCED_TAG}" ;;
esac
exit 0
"""
FAKE_TAR = r"""#!/usr/bin/env bash
echo "tar $*" >> "$CALLS"
mkdir -p "$PKG"
for f in docker-compose.yml .env.example 部署说明.md VERSION SHA256SUMS; do : > "$PKG/$f"; done
"""


def run(tmp_path, script, args, **env_extra):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("docker", FAKE_DOCKER), ("tar", FAKE_TAR), ("sha256sum", "#!/usr/bin/env bash\nexit 0\n"),
                       ("sleep", "#!/usr/bin/env bash\nexit 0\n"),
                       # GNU xargs -r (the servers are Linux); BSD xargs on macOS has no -r
                       ("xargs", '#!/usr/bin/env bash\n[ "$1" = "-r" ] && shift\nexec /usr/bin/xargs "$@"\n')):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(tmp_path / "calls.log"),
           "RUNNING_IMAGE": f"lingmou-qqbot:{TAG}", "SYNCED_TAG": TAG, **env_extra}
    result = subprocess.run([BASH, "-s", "--", *args], input=script, capture_output=True, text=True, env=env,
                            timeout=60)
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8") if (tmp_path / "calls.log").exists() else ""
    return result, calls


def deploy_dir(tmp_path) -> Path:
    d = tmp_path / "srv"
    d.mkdir()
    (d / ".env").write_text(f"QQ_APP_ID=1\nIMAGE_TAG={OLD}\n", encoding="utf-8")
    return d


def test_upgrade_runs_to_the_end_despite_stdin_readers(tmp_path):
    d = deploy_dir(tmp_path)
    pkg = "lingmou-qqbot-x"
    staging = d / ".staging" / pkg
    staging.mkdir(parents=True)
    result, calls = run(tmp_path, by_marker('echo "MODE=upgrade"'),
                        [str(d), pkg, TAG, "arm64", "linux/arm64", "0", "3", "0"], PKG=str(staging / pkg))
    assert result.returncode == 0, result.stderr
    assert "MODE=upgrade" in result.stdout and f"OLD_TAG={OLD}" in result.stdout
    assert f"IMAGE_TAG={TAG}" in (d / ".env").read_text(encoding="utf-8")
    assert "docker compose exec" in calls and "docker run --rm" in calls  # the stdin readers did run
    assert calls.rstrip().endswith("docker compose up -d")  # ...and everything after them too


def test_rollback_runs_to_the_end_despite_stdin_readers(tmp_path):
    d = deploy_dir(tmp_path)
    (d / ".env").write_text(f"IMAGE_TAG={TAG}\n", encoding="utf-8")
    result, calls = run(tmp_path, by_marker('echo "ROLLBACK_DONE=1"'), [str(d), OLD])
    assert result.returncode == 0, result.stderr
    assert "ROLLBACK_DONE=1" in result.stdout and f"IMAGE_TAG={OLD}" in (d / ".env").read_text(encoding="utf-8")
    assert calls.rstrip().endswith("docker compose up -d")


def test_verify_passes_only_when_every_check_ran(tmp_path):
    d = deploy_dir(tmp_path)
    script = by_marker("上线成功")
    good_log = "Using user plugin adapter GroupAdminQQAdapter\nReady, session_id=s"
    result, _ = run(tmp_path, script, [str(d), TAG, "0"], AGENT_LOG=good_log)
    assert result.returncode == 0 and "synced=1 adapter=1 ready=1" in result.stdout, result.stderr
    result, _ = run(tmp_path, script, [str(d), TAG, "0"], AGENT_LOG="nothing yet")
    assert result.returncode == 22  # used to fall off the end of the swallowed script with 0


def test_verify_fails_when_the_old_image_is_still_running(tmp_path):
    d = deploy_dir(tmp_path)
    result, _ = run(tmp_path, by_marker("上线成功"), [str(d), TAG, "0"],
                    RUNNING_IMAGE=f"lingmou-qqbot:{OLD}", AGENT_LOG="Using user plugin adapter GroupAdminQQAdapter\n"
                    "Ready, session_id=s")
    assert result.returncode == 23 and f"lingmou-qqbot:{OLD}" in result.stderr


def test_local_side_refuses_an_unfinished_remote_script():
    text = DEPLOY.read_text(encoding="utf-8")
    assert re.search(r'case "\$DEPLOY_MODE" in\s+first_install\|upgrade\) ;;\s+\*\) die', text)
    assert "grep -qx 'ROLLBACK_DONE=1'" in text
