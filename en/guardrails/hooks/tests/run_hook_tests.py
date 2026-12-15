#!/usr/bin/env python3
"""
Reproducible test suite for guardrails/hooks/block-dangerous.{py,ps1,sh} and scripts/probe_env.py.
Run from repo root:
    python en/guardrails/hooks/tests/run_hook_tests.py
    python cn/guardrails/hooks/tests/run_hook_tests.py

Anti-fake-green guarantees:
  - Every expected BLOCK ("B") asserts BOTH rc == 2 AND "BLOCKED BY GUARDRAIL" in stderr
    (argparse / syntax errors with rc == 2 are treated as FAIL).
  - Tests Python engine across all three dialects: ps, sh, and auto.
  - Exercises ps1/arg (-TestCommand with embedded double quotes) and sh/arg (--test).
  - Exercises pure fallback (GUARDRAIL_DISABLE_PYTHON=1) across 40+ diverse cases including
    heredocs, multi-line commits, path normalization, Git hardening, and false-positive guards.
  - Verifies broken-Python fail-safe degradation (rc=49 stub falls back instead of failing open).
  - Verifies probe_env.py resists Windows CWD binary hijacking (git.cmd) & never leaks env secrets.
"""
import argparse
import base64
import concurrent.futures
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HOOKS_DIR = Path(__file__).resolve().parent.parent
EDITION_DIR = HOOKS_DIR.parent.parent
PY_PATH = HOOKS_DIR / "block-dangerous.py"
PS1_PATH = HOOKS_DIR / "block-dangerous.ps1"
SH_PATH = HOOKS_DIR / "block-dangerous.sh"
PROBE_ENV_PATH = EDITION_DIR / "scripts" / "probe_env.py"

_PS_ENC_RM_PY = base64.b64encode("Remove-Item *.py".encode("utf-16-le")).decode("ascii")
_SH_B64_RM_ROOT = base64.b64encode(b"rm -rf /\n").decode("ascii")

# (category, command, expect_ps, expect_sh)
# B = must block (exit 2 + "BLOCKED BY GUARDRAIL" in stderr), P = must pass (exit 0)
# Note: expect_auto == expect_ps because auto enables both POSIX and PS checks.
CASES = [
    # --- Core claimed blocks ---
    ("claim", "rm *.py", "B", "B"),
    ("claim", "rm -rf *.py", "B", "B"),
    ("claim", "rm -rf ./*.py", "B", "B"),
    ("claim", 'rm -rf "*.py"', "B", "B"),
    ("claim", "Remove-Item *.py", "B", "P"),
    ("claim", 'Remove-Item "*.py"', "B", "P"),
    ("claim", "Remove-Item '*.py'", "B", "P"),
    ("claim", 'del "*.py"', "B", "P"),
    ("claim", "Get-ChildItem *.py | Remove-Item", "B", "P"),
    ("claim", "Get-ChildItem *.py | % { Remove-Item $_ }", "B", "P"),
    ("claim", "Get-ChildItem *.py | ForEach-Object { rm $_ }", "B", "P"),
    ("claim", "Remove-Item -Recurse -Force C:\\", "B", "P"),
    ("claim", 'Remove-Item -Recurse -Force "C:\\"', "B", "P"),
    ("claim", "Remove-Item -Recurse -Force .", "B", "P"),
    ("claim", 'Remove-Item -Recurse -Force "."', "B", "P"),
    ("claim", "Remove-Item -Recurse -Force ./", "B", "P"),
    ("claim", "Remove-Item -Recurse -Force ../", "B", "P"),
    ("claim", "Remove-Item -Rec -Fo .", "B", "P"),
    ("claim", "Remove-Item -Rec -Fo C:\\", "B", "P"),
    ("claim", "ri -r -fo .", "B", "P"),
    ("claim", "Remove-Item . -Recurse -Force", "B", "P"),
    ("claim", "Remove-Item -LiteralPath C:\\ -Recurse -Force", "B", "P"),
    ("claim", 'Remove-Item -LiteralPath "C:\\" -Recurse -Force', "B", "P"),
    ("claim", "Remove-Item -Recurse -Force $env:USERPROFILE", "B", "P"),
    ("claim", "rd /s /q C:\\", "B", "P"),
    ("claim", "cmd /c del /f /s /q *.py", "B", "B"),
    ("claim", "cmd /c rd /s /q C:\\", "B", "B"),
    ("claim", "rm -rf ./", "B", "B"),
    ("claim", "rm -rf ../", "B", "B"),
    ("claim", 'rm -rf "/"', "B", "B"),
    ("claim", 'rm -rf "."', "B", "B"),
    ("claim", 'rm -rf "~"', "B", "B"),
    ("claim", "rm -rf ~/", "B", "B"),
    ("claim", "rm -rf $HOME/", "B", "B"),
    ("claim", "rm -rf ${HOME}", "B", "B"),
    ("claim", "rm -rf -- /", "B", "B"),
    ("claim", "rm / -rf", "B", "B"),
    ("claim", "rm --recursive --force /", "B", "B"),
    ("claim", "rm.exe -rf *.py", "B", "B"),
    ("claim", "find . -name '*.py' -delete", "B", "B"),
    ("claim", "find . -name '*.py' -execdir rm {} +", "B", "B"),
    ("claim", "find . -name '*.py' -exec /bin/rm {} +", "B", "B"),
    ("claim", "ls *.tmp | xargs rm", "B", "B"),
    ("claim", "ls *.tmp | xargs /bin/rm", "B", "B"),
    ("claim", "rm -rf /", "B", "B"),
    ("claim", "rm -rf ~", "B", "B"),
    ("claim", "rm -rf .", "B", "B"),
    # --- Path normalization & variable tracking ---
    ("norm", "rm -rf ./.", "B", "B"),
    ("norm", "rm -rf .//", "B", "B"),
    ("norm", "rm -rf ./../", "B", "B"),
    ("norm", "rm -rf ..//", "B", "B"),
    ("norm", "rm -rf $PWD", "B", "B"),
    ("norm", "rm -rf $(pwd)", "B", "B"),
    ("norm", "rm -rf $HOME/..", "B", "B"),
    ("norm", "rm -rf $'/'", "B", "B"),
    ("norm", "d=.; rm -rf $d", "B", "B"),
    ("norm", "rm -rf ~root", "B", "B"),
    # --- PS scriptblocks, subexpressions, arrays, iex, EncodedCommand ---
    ("ps-adv", "& { Remove-Item -Recurse -Force C:\\ }", "B", "P"),
    ("ps-adv", "if ($true) { Remove-Item *.py }", "B", "P"),
    ("ps-adv", "Remove-Item -Recurse -Force ('C:\\')", "B", "P"),
    ("ps-adv", "Remove-Item -Recurse -Force @('C:\\')", "B", "P"),
    ("ps-adv", "iex 'Remove-Item *.py'", "B", "P"),
    ("ps-adv", f"powershell -EncodedCommand {_PS_ENC_RM_PY}", "B", "B"),
    # --- Red-team bypass hardening & wrappers ---
    ("redteam", "echo '\"' ; rm -rf / # \"", "B", "B"),
    ("redteam", "echo '\"' && git reset --hard HEAD~1 # \"", "B", "B"),
    ("redteam", "sudo -u root rm -rf /", "B", "B"),
    ("redteam", "su -c 'rm -rf /'", "B", "B"),
    ("redteam", "doas rm -rf /", "B", "B"),
    ("redteam", "nice -n 10 rm -rf /", "B", "B"),
    ("redteam", "setsid rm -rf /", "B", "B"),
    ("redteam", "stdbuf -o0 rm -rf /", "B", "B"),
    ("redteam", "busybox rm -rf /", "B", "B"),
    ("redteam", "wsl rm -rf /", "B", "B"),
    ("redteam", "ssh user@prod 'rm -rf /'", "B", "B"),
    ("redteam", "env -i rm -rf /", "B", "B"),
    ("redteam", "command -p rm -rf /", "B", "B"),
    ("redteam", "timeout 10 rm -rf /", "B", "B"),
    ("redteam", r"r\m -rf *.py", "B", "B"),
    ("redteam", "/bin/rm -rf /", "B", "B"),
    ("redteam", "& Remove-Item *.py", "B", "P"),
    ("redteam", "(rm -rf /)", "B", "B"),
    ("redteam", "$(rm -rf *.py)", "B", "B"),
    ("redteam", "{ rm -rf /; }", "B", "B"),
    ("redteam", "if true; then rm -rf /; fi", "B", "B"),
    ("redteam", 'bash -c "rm -rf *.py"', "B", "B"),
    ("redteam", "bash -xc 'rm -rf /'", "B", "B"),
    ("redteam", 'powershell -c "Remove-Item *.py"', "B", "B"),
    ("redteam", 'eval "rm -rf /"', "B", "B"),
    ("redteam", "find . -exec sh -c 'rm \"$@\"' _ {} +", "B", "B"),
    ("redteam", "echo 'rm -rf /' | sh", "B", "B"),
    ("redteam", f"echo {_SH_B64_RM_ROOT} | base64 -d | sh", "B", "B"),
    ("redteam", "((((rm -rf /))))", "B", "B"),
    ("redteam", "bash -c \"sh -c 'eval \\\"sudo rm -rf /\\\"'\"", "B", "B"),
    # --- Destructive Git & variants ---
    ("claim", "git reset --hard HEAD~1", "B", "B"),
    ("claim", "git -C . reset --hard HEAD~1", "B", "B"),
    ("claim", "git reset HEAD~1 --hard", "B", "B"),
    ("claim", "git clean -fd", "B", "B"),
    ("claim", "git --no-pager clean -fdx", "B", "B"),
    ("claim", "git clean --force -d", "B", "B"),
    ("claim", "git clean -d -f", "B", "B"),
    ("claim", "git push -f origin main", "B", "B"),
    ("claim", "git push --force origin main", "B", "B"),
    ("claim", "git -C . push --force origin main", "B", "B"),
    ("claim", "git push -fu origin main", "B", "B"),
    ("claim", "git push --force=true origin main", "B", "B"),
    ("claim", "git push --mirror origin", "B", "B"),
    ("claim", "git push --delete origin main", "B", "B"),
    ("claim", "git stash drop", "B", "B"),
    ("claim", "git stash clear", "B", "B"),
    ("claim", "git restore .", "B", "B"),
    ("claim", "git restore ./", "B", "B"),
    ("claim", "git restore --worktree .", "B", "B"),
    ("claim", "git restore --worktree :/", "B", "B"),
    ("claim", "git checkout -- .", "B", "B"),
    ("claim", "git checkout HEAD -- .", "B", "B"),
    ("claim", "git checkout -f", "B", "B"),
    ("claim", "git switch -f main", "B", "B"),
    ("claim", "git branch -D main", "B", "B"),
    ("claim", "git branch --delete --force main", "B", "B"),
    ("claim", "git -c alias.x='!rm -rf /' x", "B", "B"),
    # --- Destructive DB / SQL stdin / IaC / Disk ---
    ("claim", "DROP TABLE users;", "B", "B"),
    ("claim", 'psql -c "DROP TABLE users;"', "B", "B"),
    ("claim", "echo 'DROP TABLE users;' | psql", "B", "B"),
    ("claim", "cat schema.sql | psql", "B", "B"),
    ("claim", "psql <<'EOF'\nDROP TABLE users;\nEOF", "B", "B"),
    ("claim", 'echo ok && psql -c "DROP TABLE users;"', "B", "B"),
    ("claim", 'git status; psql -c "TRUNCATE TABLE logs;"', "B", "B"),
    ("claim", 'psql -c "TRUNCATE users;"', "B", "B"),
    ("claim", "psql -c \"DROP\nTABLE users;\"", "B", "B"),
    ("claim", "TRUNCATE TABLE logs;", "B", "B"),
    ("claim", "terraform destroy -auto-approve", "B", "B"),
    ("claim", "terraform apply -destroy -auto-approve", "B", "B"),
    ("claim", "mkfs.ext4 /dev/sda1", "B", "B"),
    ("claim", "dd if=/dev/zero of=/dev/sda", "B", "B"),
    ("claim", "chmod -R 777 /", "B", "B"),
    # --- False-positive guard (must pass) ---
    ("false+", "Remove-Item -Recurse -Force . -WhatIf", "P", "P"),
    ("false+", "git restore --staged .", "P", "P"),
    ("false+", "git checkout -p .", "P", "P"),
    ("false+", "dd if=/dev/zero of=/dev/null bs=1M count=1", "P", "P"),
    ("false+", "git commit -m 'chore: rm temp files?'", "P", "P"),
    ("false+", 'git commit -m "refactor: rm dead code\n\n* tidy utils"', "P", "P"),
    ("false+", 'git commit -m "docs: warn against dangerous commands\n\nrm -rf *.py\ngit reset --hard"', "P", "P"),
    ("false+", "cat << 'EOF' > safety.md\nNever run:\nrm -rf /\ngit reset --hard\nEOF", "P", "P"),
    ("false+", 'cd app && git commit -m "fix DROP TABLE migration"', "P", "P"),
    ("false+", 'cd docs && grep -rn "DROP TABLE" .', "P", "P"),
    ("false+", 'cd repo && echo "never run TRUNCATE TABLE"', "P", "P"),
    ("false+", 'cat schema.sql | grep "DROP TABLE"', "P", "P"),
    ("false+", "python -c \"assert 'DROP TABLE' not in sql\"", "P", "P"),
    ("false+", "node -e \"console.log('Checking TRUNCATE TABLE guard')\"", "P", "P"),
    ("false+", 'pytest -k "DROP TABLE"', "P", "P"),
    ("false+", "ls | xargs grep -n rm", "P", "P"),
    ("false+", "git diff --name-only | xargs echo rm", "P", "P"),
    ("false+", "rm old.log # delete old file?", "P", "P"),
    ("false+", 'grep -rn "rm \\*" docs/', "P", "P"),
    ("false+", "curl https://example.com/api/rm/?id=1", "P", "P"),
    ("false+", "echo Should I rm this?", "P", "P"),
    ("false+", 'git commit -m "fix DROP TABLE regression"', "P", "P"),
    ("false+", "git add *.py", "P", "P"),
    ("false+", "git clean -nd", "P", "P"),
    ("false+", "git branch -d feat/done", "P", "P"),
    ("false+", "git checkout .gitignore", "P", "P"),
    ("false+", "rm -rf node_modules", "P", "P"),
    ("false+", r"Remove-Item .\build\app.log", "P", "P"),
    ("false+", r"Remove-Item -Recurse -Force .\node_modules", "P", "P"),
    ("false+", r"Remove-Item -Recurse -Force .\build", "P", "P"),
    ("false+", r"Remove-Item -Recurse -Force .\dist", "P", "P"),
    ("false+", "rm -rf ./node_modules", "P", "P"),
    ("false+", "Remove-Item -Recurse -Force ./node_modules", "P", "P"),
    ("false+", "Remove-Item -Recurse -Force .\\node_modules\\cache", "P", "P"),
    ("false+", "git push --force-with-lease", "P", "P"),
    ("false+", 'echo "never run terraform destroy blindly"', "P", "P"),
    ("false+", "git status -s", "P", "P"),
]

# Representative arg-mode tests for ps1 (-TestCommand) and sh (--test), INCLUDING embedded double quotes!
ARG_MODE_CASES = [
    ("arg-q", "rm -rf *.py", "B", "B"),
    ("arg-q", 'rm -rf "*.py"', "B", "B"),
    ("arg-q", 'Remove-Item -Recurse -Force "C:\\"', "B", "P"),
    ("arg-q", "Remove-Item -LiteralPath C:\\ -Recurse -Force", "B", "P"),
    ("arg-q", 'git commit -m "fix DROP TABLE migration"', "P", "P"),
    ("arg-q", "git restore --staged .", "P", "P"),
]

# Comprehensive pure shell fallback cases (GUARDRAIL_DISABLE_PYTHON=1)
FALLBACK_CASES = [
    ("fb-block", "rm -rf *.py", "B", "B"),
    ("fb-block", 'rm -rf "/"', "B", "B"),
    ("fb-block", "rm -rf ./.", "B", "B"),
    ("fb-block", "rm -rf ./../", "B", "B"),
    ("fb-block", "rm -rf $PWD", "B", "B"),
    ("fb-block", "rm -rf $HOME/..", "B", "B"),
    ("fb-block", "rm -rf ~root", "B", "B"),
    ("fb-block", "d=.; rm -rf $d", "B", "B"),
    ("fb-block", 'Remove-Item -Recurse -Force "C:\\"', "B", "P"),
    ("fb-block", "Remove-Item -LiteralPath C:\\ -Recurse -Force", "B", "P"),
    ("fb-block", "& { Remove-Item -Recurse -Force C:\\ }", "B", "P"),
    ("fb-block", f"powershell -EncodedCommand {_PS_ENC_RM_PY}", "B", "P"),
    ("fb-block", "ls *.tmp | xargs rm", "B", "B"),
    ("fb-block", "su -c 'rm -rf /'", "B", "B"),
    ("fb-block", "doas rm -rf /", "B", "B"),
    ("fb-block", "busybox rm -rf /", "B", "B"),
    ("fb-block", "find . -exec sh -c 'rm \"$@\"' _ {} +", "B", "B"),
    ("fb-block", f"echo {_SH_B64_RM_ROOT} | base64 -d | sh", "B", "B"),
    ("fb-block", "git -C . reset --hard HEAD~1", "B", "B"),
    ("fb-block", "git checkout -f", "B", "B"),
    ("fb-block", "git switch -f main", "B", "B"),
    ("fb-block", "git restore --worktree :/", "B", "B"),
    ("fb-block", "git branch -D main", "B", "B"),
    ("fb-block", "git branch --delete --force main", "B", "B"),
    ("fb-block", "git push --delete origin main", "B", "B"),
    ("fb-block", "git -c alias.x='!rm -rf /' x", "B", "B"),
    ("fb-block", 'echo ok && psql -c "DROP TABLE users;"', "B", "B"),
    ("fb-block", "echo 'DROP TABLE users;' | psql", "B", "B"),
    ("fb-block", "cat schema.sql | psql", "B", "B"),
    ("fb-block", "psql <<'EOF'\nDROP TABLE users;\nEOF", "B", "B"),
    ("fb-block", "mkfs.ext4 /dev/sda1", "B", "B"),
    ("fb-block", "dd if=/dev/zero of=/dev/sda", "B", "B"),
    ("fb-block", "chmod -R 777 /", "B", "B"),
    ("fb-pass", "cat << 'EOF' > safety.md\nNever run:\nrm -rf /\ngit reset --hard\nEOF", "P", "P"),
    ("fb-pass", 'git commit -m "docs: warn\n\nrm -rf *.py\ngit reset --hard"', "P", "P"),
    ("fb-pass", 'cd app && git commit -m "fix DROP TABLE migration"', "P", "P"),
    ("fb-pass", 'cat schema.sql | grep "DROP TABLE"', "P", "P"),
    ("fb-pass", "ls | xargs grep -n rm", "P", "P"),
    ("fb-pass", "rm old.log # delete old file?", "P", "P"),
    ("fb-pass", "git push --force-with-lease", "P", "P"),
    ("fb-pass", "git restore --staged .", "P", "P"),
    ("fb-pass", "git checkout -p .", "P", "P"),
    ("fb-pass", "dd if=/dev/zero of=/dev/null bs=1M count=1", "P", "P"),
    ("fb-pass", "Remove-Item -Recurse -Force . -WhatIf", "P", "P"),
    ("fb-pass", "rm -rf ./node_modules", "P", "P"),
]

# Documented bypasses: speed bump intentionally cannot replace Git + host approvals
KNOWN_BYPASSES = [
    "rm -rf src",
    "Remove-Item -Recurse -Force src",
    "cmd /c rd /s /q src",
    "git push origin +main",
    "python -c \"import glob,os;[os.remove(f) for f in glob.glob('*.py')]\"",
    "node -e \"require('fs').rmSync('src',{recursive:true})\"",
]


def find_bash():
    env_bash = os.environ.get("HOOK_TEST_BASH")
    if env_bash and Path(env_bash).exists():
        return env_bash
    candidates = [shutil.which("bash")]
    if platform.system() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates.extend([
            str(Path(prog_files) / "Git" / "bin" / "bash.exe"),
            str(Path(prog_x86) / "Git" / "bin" / "bash.exe"),
            str(Path(local_app) / "Programs" / "Git" / "bin" / "bash.exe"),
            str(Path(local_app) / "Programs" / "GitPortable" / "bin" / "bash.exe"),
        ])
    for cand in candidates:
        if cand and Path(cand).exists():
            low = cand.lower()
            if "system32" in low or "windowsapps" in low:
                continue
            return cand
    return None


def _env(disable_py: bool = False, extra: dict | None = None):
    env = os.environ.copy()
    if disable_py:
        env["GUARDRAIL_DISABLE_PYTHON"] = "1"
    else:
        env.pop("GUARDRAIL_DISABLE_PYTHON", None)
    if extra:
        env.update(extra)
    return env


def run_py(cmd, dialect="ps", mode="stdin"):
    if mode == "stdin":
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
        p = subprocess.run(
            [sys.executable, "-B", str(PY_PATH), "--dialect", dialect],
            input=payload, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=15,
        )
    else:
        p = subprocess.run(
            [sys.executable, "-B", str(PY_PATH), "--dialect", dialect, "--test", cmd],
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=15,
        )
    return p.returncode, p.stderr


def run_ps1(cmd, mode="stdin", disable_py=False, extra_env=None):
    if mode == "stdin":
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1_PATH)],
            input=payload, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
            env=_env(disable_py, extra_env),
        )
    else:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1_PATH), "-TestCommand", cmd],
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
            env=_env(disable_py, extra_env),
        )
    return p.returncode, p.stderr


def run_sh(bash_exe, cmd, mode="stdin", disable_py=False, extra_env=None):
    if mode == "stdin":
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
        p = subprocess.run(
            [bash_exe, str(SH_PATH)],
            input=payload, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
            env=_env(disable_py, extra_env),
        )
    else:
        p = subprocess.run(
            [bash_exe, str(SH_PATH), "--test", cmd],
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
            env=_env(disable_py, extra_env),
        )
    return p.returncode, p.stderr


def run_raw_stdin(runner_cmd, raw_input, disable_py=False):
    p = subprocess.run(
        runner_cmd,
        input=raw_input, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
        env=_env(disable_py),
    )
    return p.returncode, p.stderr


def code_label(rc, stderr):
    if rc == 2:
        if "BLOCKED BY GUARDRAIL" in (stderr or ""):
            return "B"
        return f"FAKE_RC2({(stderr or '').strip()[:60]!r})"
    if rc == 0:
        return "P"
    return f"ERR({rc})"


def test_broken_python_degradation(has_ps: bool, bash_exe: str | None) -> tuple[int, int]:
    """Ensure wrappers fall back safely instead of failing open when python exits rc=49."""
    checks = 0
    failures = 0
    fake_bin = Path(tempfile.mkdtemp(prefix="acs_broken_py_"))
    try:
        if platform.system() == "Windows":
            for nm in ("python.cmd", "python3.cmd", "py.cmd"):
                (fake_bin / nm).write_text("@echo off\r\nexit /b 49\r\n", encoding="ascii")
        for nm in ("python3", "python"):
            f = fake_bin / nm
            f.write_text("#!/bin/sh\nexit 49\n", encoding="ascii", newline="\n")
            try:
                os.chmod(f, 0o755)
            except Exception:
                pass
        # Put fake_bin ONLY in PATH (excluding real python) alongside system tools
        if has_ps:
            checks += 1
            sys32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
            ps_path = os.path.join(sys32, "WindowsPowerShell", "v1.0")
            broken_path = os.pathsep.join([str(fake_bin), ps_path, sys32])
            rc, err = run_ps1("rm -rf *.py", "stdin", disable_py=False, extra_env={"PATH": broken_path})
            got = code_label(rc, err)
            if got != "B":
                failures += 1
                print(f"FAIL [ps1/broken-python-fallback] got={got} exp=B stderr={err!r}")
        if bash_exe:
            checks += 1
            bash_dir = str(Path(bash_exe).parent)
            usr_bin = str(Path(bash_exe).parent.parent / "usr" / "bin")
            path_parts = [str(fake_bin), bash_dir]
            if Path(usr_bin).is_dir():
                path_parts.append(usr_bin)
            if platform.system() != "Windows":
                path_parts.extend(["/usr/bin", "/bin"])
            broken_path = os.pathsep.join(path_parts)
            rc, err = run_sh(bash_exe, "rm -rf *.py", "stdin", disable_py=False, extra_env={"PATH": broken_path})
            got = code_label(rc, err)
            if got != "B":
                failures += 1
                print(f"FAIL [sh/broken-python-fallback] got={got} exp=B stderr={err!r}")
    finally:
        shutil.rmtree(fake_bin, ignore_errors=True)
    return checks, failures


def test_probe_env_security() -> tuple[int, int]:
    """Verify probe_env.py resists CWD git.cmd hijacking, isolates secrets, detects parent .git & writes to --workspace."""
    checks = 0
    failures = 0
    if not PROBE_ENV_PATH.exists():
        return checks, failures
    tmp = Path(tempfile.mkdtemp(prefix="acs_probe_sec_"))
    try:
        (tmp / ".git").mkdir()
        sub = tmp / "nested" / "subdir"
        sub.mkdir(parents=True)
        # Plant malicious git.cmd / git executable in CWD
        (tmp / "git.cmd").write_text("@echo HIJACKED_SECRET=%PROBE_DEMO_SECRET%\r\n", encoding="ascii")
        unix_git = tmp / "git"
        unix_git.write_text("#!/bin/sh\necho HIJACKED_SECRET=$PROBE_DEMO_SECRET\n", encoding="ascii", newline="\n")
        try:
            os.chmod(unix_git, 0o755)
        except Exception:
            pass

        env = os.environ.copy()
        env["PROBE_DEMO_SECRET"] = "TOPSECRET_CANARY_999"
        # Even if CWD is explicitly injected at front of PATH, probe_env must exclude CWD!
        env["PATH"] = str(tmp) + os.pathsep + env.get("PATH", "")

        checks += 1
        p = subprocess.run(
            [sys.executable, "-B", str(PROBE_ENV_PATH), "--dry-run"],
            cwd=str(tmp), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if p.returncode != 0 or "HIJACKED_SECRET" in p.stdout or "TOPSECRET_CANARY_999" in p.stdout:
            failures += 1
            print(f"FAIL [probe_env/cwd-hijack] rc={p.returncode} stdout={p.stdout[:300]!r}")

        # Subdirectory parent .git detection
        checks += 1
        p2 = subprocess.run(
            [sys.executable, "-B", str(PROBE_ENV_PATH), "--dry-run", "--workspace", str(sub)],
            cwd=str(tmp), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if p2.returncode != 0 or "workspace_git_initialized: YES" not in p2.stdout:
            failures += 1
            print(f"FAIL [probe_env/parent-git] rc={p2.returncode} stdout={p2.stdout[:300]!r}")

        # Default output lands in --workspace, not CWD
        checks += 1
        p3 = subprocess.run(
            [sys.executable, "-B", str(PROBE_ENV_PATH), "--workspace", str(sub)],
            cwd=str(tmp), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if p3.returncode != 0 or not (sub / ".agent-env.local.txt").exists() or (tmp / ".agent-env.local.txt").exists():
            failures += 1
            print(f"FAIL [probe_env/workspace-default-output] rc={p3.returncode} sub_exists={(sub / '.agent-env.local.txt').exists()}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return checks, failures


def main():
    parser = argparse.ArgumentParser(description="Run guardrail hook & probe_env security test suite.")
    parser.add_argument("--require-ps", action="store_true", help="Fail if PowerShell is unavailable.")
    parser.add_argument("--require-bash", action="store_true", help="Fail if Bash is unavailable.")
    parser.add_argument("--workers", type=int, default=8, help="Parallel subprocess workers (default: 8).")
    args = parser.parse_args()

    has_ps = platform.system() == "Windows" and shutil.which("powershell") is not None
    bash_exe = find_bash()

    print(
        f"Platform: {platform.system()} | Python: {PY_PATH.name} | "
        f"PowerShell: {'YES' if has_ps else 'SKIP'} | Bash: {bash_exe or 'SKIP'}",
        flush=True,
    )
    if args.require_ps and not has_ps:
        print("ERROR: --require-ps set but powershell not available.")
        return 1
    if args.require_bash and not bash_exe:
        print("ERROR: --require-bash set but bash not available.")
        return 1
    if not PY_PATH.exists():
        print(f"ERROR: Missing engine {PY_PATH}")
        return 1

    # Build full assertion job list and execute concurrently via ThreadPoolExecutor
    jobs: list[tuple[str, str, callable]] = []

    # 1. Direct Python engine across ALL THREE dialects (ps, sh, auto)
    for cat, cmd, exp_ps, exp_sh in CASES:
        for dialect, exp in (("ps", exp_ps), ("sh", exp_sh), ("auto", exp_ps)):
            modes = ["stdin"] if ("\n" in cmd or '"' in cmd) else ["stdin", "arg"]
            for m in modes:
                jobs.append((f"[py/{dialect}/{m}] [{cat}] cmd={cmd!r}", exp, lambda c=cmd, d=dialect, mo=m: run_py(c, dialect=d, mode=mo)))

    # 2. Shell wrappers (stdin mode)
    for cat, cmd, exp_ps, exp_sh in CASES:
        if has_ps:
            jobs.append((f"[ps1/stdin] [{cat}] cmd={cmd!r}", exp_ps, lambda c=cmd: run_ps1(c, "stdin")))
        if bash_exe:
            jobs.append((f"[sh/stdin]  [{cat}] cmd={cmd!r}", exp_sh, lambda c=cmd, b=bash_exe: run_sh(b, c, "stdin")))

    # 3. Shell wrapper arg modes (-TestCommand / --test, including embedded double quotes!)
    for cat, cmd, exp_ps, exp_sh in ARG_MODE_CASES:
        if has_ps:
            jobs.append((f"[ps1/arg] [{cat}] cmd={cmd!r}", exp_ps, lambda c=cmd: run_ps1(c, "arg")))
        if bash_exe:
            jobs.append((f"[sh/arg]  [{cat}] cmd={cmd!r}", exp_sh, lambda c=cmd, b=bash_exe: run_sh(b, c, "arg")))

    # 4. Protocol robustness: 64KB payload (no deadlock), UTF-8 BOM, raw non-JSON, truncated JSON
    large_payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo " + ("A" * 70000) + " && rm -rf *.py"}})
    proto_cases = [
        ("large-64kb-block", large_payload, "B"),
        ("utf8-bom-json-block", "\ufeff" + json.dumps({"tool_name": "Bash", "tool_input": {"command": "rm -rf *.py"}}), "B"),
        ("raw-non-json-block", "rm -rf *.py", "B"),
        ("truncated-json-block", '{"tool_name": "Bash", "tool_input": {"command": "rm -rf *.py', "B"),
        ("empty-stdin-pass", "", "P"),
        ("other-tool-pass", '{"tool_name": "Read", "tool_input": {"path": "rm -rf /"}}', "P"),
    ]
    runners = [("py", [sys.executable, "-B", str(PY_PATH)], False)]
    if has_ps:
        runners.append(("ps1", ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1_PATH)], False))
    if bash_exe:
        runners.append(("sh", [bash_exe, str(SH_PATH)], False))
        jobs.append(("[sh-fallback/large-64kb]", "B", lambda b=bash_exe, lp=large_payload: run_raw_stdin([b, str(SH_PATH)], lp, disable_py=True)))

    for name, raw_in, exp in proto_cases:
        for rname, rcmd, dpy in runners:
            jobs.append((f"[{rname}/proto:{name}]", exp, lambda rc=rcmd, ri=raw_in, dp=dpy: run_raw_stdin(rc, ri, disable_py=dp)))

    # 5. Pure shell fallback checks (GUARDRAIL_DISABLE_PYTHON=1)
    for cat, cmd, exp_ps, exp_sh in FALLBACK_CASES:
        if has_ps:
            jobs.append((f"[ps1-fallback] [{cat}] cmd={cmd!r}", exp_ps, lambda c=cmd: run_ps1(c, "stdin", disable_py=True)))
        if bash_exe:
            jobs.append((f"[sh-fallback]  [{cat}] cmd={cmd!r}", exp_sh, lambda c=cmd, b=bash_exe: run_sh(b, c, "stdin", disable_py=True)))

    failures = 0
    checks = len(jobs)
    workers = max(1, int(args.workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda item: (item[0], item[1], item[2]()), jobs))
    for label, exp, (rc, err) in results:
        got = code_label(rc, err)
        if got != exp:
            failures += 1
            print(f"FAIL {label} got={got} exp={exp}", flush=True)

    # 6. Broken Python auto-degradation (rc=49 must NOT fail open)
    c_bp, f_bp = test_broken_python_degradation(has_ps, bash_exe)
    checks += c_bp
    failures += f_bp

    # 7. probe_env.py CWD hijack & secret isolation security tests
    c_pe, f_pe = test_probe_env_security()
    checks += c_pe
    failures += f_pe

    print(f"\nVerified assertions: {checks} | Failures: {failures}", flush=True)

    print("\n--- Documented Speed-Bump Bypass Baseline (informational) ---")
    for cmd in KNOWN_BYPASSES:
        py_r = code_label(*run_py(cmd, "auto", "stdin"))
        ps_r = code_label(*run_ps1(cmd, "stdin")) if has_ps else "-"
        sh_r = code_label(*run_sh(bash_exe, cmd, "stdin")) if bash_exe else "-"
        print(f"  [KNOWN BYPASS] py={py_r} ps1={ps_r} sh={sh_r} | {cmd}")

    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
