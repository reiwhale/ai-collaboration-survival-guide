#!/usr/bin/env python3
"""
Cross-Platform Host Environment Probe (probe_env.py)
Purpose: Capture OS, default shell, locale/codepage encoding, installed CLI toolchains,
and known platform pitfalls into a local gitignored file (`.agent-env.local.txt`; writes
by default, pass `--dry-run` for strictly read-only stdout preview).
Safety:
  1. Never reads or forwards user secrets, `.env`, API keys, or custom env vars to child
     processes (subprocesses receive a minimal system-only environment allowlist).
  2. Resolves binaries strictly from sanitized PATH directories excluding CWD and
     `--workspace`, preventing Windows CWD binary hijacking (e.g., malicious `git.cmd`).
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import locale
import os
import platform
import subprocess
import sys
from pathlib import Path

TOOL_SPECS: list[tuple[str, list[str], list[str]]] = [
    ("git", ["git"], ["--version"]),
    ("python", ["python3", "python", "py"], ["--version"]),
    ("node", ["node"], ["-v"]),
    ("npm", ["npm.cmd", "npm"] if os.name == "nt" else ["npm"], ["-v"]),
    ("pnpm", ["pnpm.cmd", "pnpm"] if os.name == "nt" else ["pnpm"], ["-v"]),
    ("uv", ["uv"], ["--version"]),
    ("go", ["go"], ["version"]),
    ("cargo", ["cargo"], ["--version"]),
    ("rustc", ["rustc"], ["--version"]),
    ("java", ["java"], ["-version"]),
    ("gcc", ["gcc"], ["--version"]),
    ("rg", ["rg"], ["--version"]),
    ("docker", ["docker"], ["--version"]),
]

_SAFE_ENV_KEYS_NT = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "LOCALAPPDATA", "USERPROFILE",
)
_SAFE_ENV_KEYS_POSIX = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


def _sanitized_env() -> dict[str, str]:
    """Build a minimal system-only environment so no user secrets/tokens ever leak to child probes."""
    keys = _SAFE_ENV_KEYS_NT if os.name == "nt" else _SAFE_ENV_KEYS_POSIX
    env: dict[str, str] = {}
    for k in keys:
        v = os.environ.get(k)
        if v is not None:
            env[k] = v
    if os.name == "nt":
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def _excluded_dirs(workspace_dir: Path | None) -> set[Path]:
    dirs: set[Path] = set()
    for cand in (Path.cwd(), workspace_dir):
        if cand is not None:
            try:
                dirs.add(cand.resolve())
            except Exception:
                pass
    return dirs


def _safe_which(cmd: str, workspace_dir: Path | None = None) -> str | None:
    """
    Resolve an executable strictly from sanitized PATH directories, explicitly excluding
    CWD, empty PATH entries, `.`, and workspace_dir (mitigates Windows CWD binary hijacking).
    """
    path_env = os.environ.get("PATH", "")
    if not path_env:
        return None
    excluded = _excluded_dirs(workspace_dir)
    path_dirs = path_env.split(os.pathsep)

    if os.name == "nt":
        pathext_raw = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        exts = [e.lower() for e in pathext_raw.split(";") if e.strip()]
        has_ext = Path(cmd).suffix.lower() in exts
        names = [cmd] if has_ext else [cmd + ext for ext in exts]
    else:
        names = [cmd]

    for raw_dir in path_dirs:
        entry = raw_dir.strip().strip('"')
        if not entry or entry in (".", "./", ".\\"):
            continue
        try:
            dir_path = Path(entry).resolve()
        except Exception:
            continue
        if dir_path in excluded or not dir_path.is_dir():
            continue
        for nm in names:
            cand = dir_path / nm
            try:
                if cand.is_file():
                    if os.name == "nt" or os.access(cand, os.X_OK):
                        return str(cand)
            except Exception:
                continue
    return None


def _run_readonly(cmd: list[str], timeout: float = 2.5) -> str:
    """Run a quick read-only version command in an isolated system-only env."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_sanitized_env(),
        )
        raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped[:120]
        return f"(exit={proc.returncode}, no output)"
    except Exception as exc:
        return f"(probe failed: {type(exc).__name__})"


def _detect_os_info() -> str:
    """Detect human-accurate OS version (handling Windows 11 Build >= 22000 correctly)."""
    machine = platform.machine()
    if os.name == "nt" and hasattr(sys, "getwindowsversion"):
        win = sys.getwindowsversion()
        if win.major == 10 and win.build >= 22000:
            return f"Windows 11 (Build {win.build}, {machine})"
        return f"Windows {platform.release()} (Build {win.build}, {machine})"
    return f"{platform.system()} {platform.release()} ({machine})"


def _detect_encoding_info() -> list[str]:
    """Detect Python preferred encoding plus real Windows ANSI/Console codepages (unaffected by PYTHONUTF8=1)."""
    pref_enc = locale.getpreferredencoding(False)
    lines = [f"locale_preferred_encoding: {pref_enc}"]
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            acp = int(k32.GetACP())
            con_cp = int(k32.GetConsoleOutputCP())
            lines.append(f"windows_ansi_codepage: cp{acp}")
            lines.append(f"windows_console_codepage: cp{con_cp}")
        except Exception:
            pass
    return lines


def _find_git_root(workspace_dir: Path) -> Path | None:
    """Walk upward from workspace_dir to detect a parent Git repository (matches git rev-parse semantics)."""
    cur = workspace_dir.resolve()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _is_ignored_in_gitignore(workspace_dir: Path, filename: str) -> bool:
    git_root = _find_git_root(workspace_dir)
    check_roots = [workspace_dir]
    if git_root and git_root != workspace_dir:
        check_roots.append(git_root)
    for root in check_roots:
        gi = root / ".gitignore"
        if gi.is_file():
            try:
                for line in gi.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if s in (filename, "/" + filename, "**/" + filename):
                        return True
            except Exception:
                pass
    return False


def _detect_posix_login_shell() -> str:
    """Read login shell name via pwd database without touching user environment variables."""
    try:
        import pwd

        pw = pwd.getpwuid(os.getuid())
        if pw.pw_shell:
            return Path(pw.pw_shell).name
    except Exception:
        pass
    return "sh"


def _detect_shell_notes(workspace_dir: Path) -> list[str]:
    """Inspect shell availability and common platform pitfalls without touching secrets."""
    notes: list[str] = []
    if os.name == "nt":
        ps5 = _safe_which("powershell", workspace_dir)
        pwsh7 = _safe_which("pwsh", workspace_dir)
        notes.append(f"powershell_5_1: {'available' if ps5 else 'missing'}")
        notes.append(f"pwsh_7: {'available' if pwsh7 else 'missing (do NOT call pwsh)'}")
        if ps5:
            policy = _run_readonly([ps5, "-NoProfile", "-Command", "Get-ExecutionPolicy"])
            notes.append(f"powershell_execution_policy: {policy}")
            if "Restricted" in policy or "AllSigned" in policy:
                notes.append("pitfall_ps_wrapper: npm/pnpm .ps1 wrappers may be blocked -> use npm.cmd / pnpm.cmd")
        notes.append("pitfall_ps5_encoding: PowerShell 5.1 misreads UTF-8 without BOM -> prefer .py / .mjs for text processing")
        notes.append("pitfall_ps5_syntax: PowerShell 5.1 does not support '&&' chaining -> use separate lines or ';'")
    else:
        shell_bin = _detect_posix_login_shell()
        notes.append(f"default_shell_name: {shell_bin}")
        notes.append("line_ending: LF")
    return notes


def _detect_tools(workspace_dir: Path) -> tuple[list[str], list[str]]:
    """Probe installed CLI toolchains from sanitized PATH only (never CWD/workspace)."""
    found: list[str] = []
    missing: list[str] = []
    for label, candidates, args in TOOL_SPECS:
        exe_path = None
        used_cmd = ""
        for cand in candidates:
            resolved = _safe_which(cand, workspace_dir)
            if resolved:
                exe_path = resolved
                used_cmd = cand
                break
        if exe_path:
            ver = _run_readonly([exe_path, *args])
            found.append(f"- {label} (`{used_cmd}`): {ver}")
        else:
            missing.append(label)
    return found, missing


def build_profile(workspace_dir: Path) -> str:
    """Build concise host environment profile text for local agent consumption."""
    now_str = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z")
    sys_info = _detect_os_info()
    py_ver = platform.python_version()
    enc_lines = _detect_encoding_info()
    git_root = _find_git_root(workspace_dir)

    shell_notes = _detect_shell_notes(workspace_dir)
    found_tools, missing_tools = _detect_tools(workspace_dir)

    lines = [
        "# .agent-env.local.txt (LOCAL ONLY - DO NOT COMMIT TO GIT)",
        "# Refresh trigger: tell your AI `sync local environment` or `/sync-env` (use `--dry-run` for read-only stdout).",
        f"generated_at: {now_str}",
        f"os: {sys_info}",
        f"python_runtime: {py_ver}",
        *enc_lines,
        f"workspace_git_initialized: {'YES' if git_root else 'NO (WARNING: run git init before letting AI edit files!)'}",
        "",
        "[shell_and_platform_notes]",
        *[f"- {item}" for item in shell_notes],
        "",
        "[available_toolchains]",
        *(found_tools if found_tools else ["- (none detected)"]),
        "",
        "[not_in_path_do_not_call]",
        f"- {', '.join(missing_tools) if missing_tools else '(none)'}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Generate local-only host environment profile for AI coding agents.")
    parser.add_argument(
        "--output",
        default=None,
        help="Output file path (default: <workspace>/.agent-env.local.txt)",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Target workspace directory to check for .git and write default output (default: CWD)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print profile to stdout without writing any file",
    )
    parser.add_argument(
        "--no-clobber",
        action="store_true",
        help="Fail instead of overwriting an existing output file",
    )
    args = parser.parse_args(argv)

    ws_dir = Path(args.workspace).resolve() if args.workspace else Path.cwd().resolve()
    if args.output is None:
        out_path = (ws_dir / ".agent-env.local.txt").resolve()
    else:
        raw_out = Path(args.output)
        out_path = raw_out.resolve() if raw_out.is_absolute() else (ws_dir / raw_out).resolve()

    content = build_profile(ws_dir)

    if args.dry_run:
        print(content)
        return 0

    existed = out_path.exists()
    if existed and args.no_clobber:
        print(f"ERROR: output already exists (--no-clobber): {out_path}", file=sys.stderr)
        return 1

    if not _is_ignored_in_gitignore(ws_dir, out_path.name):
        print(
            f"WARNING: `{out_path.name}` is not listed in .gitignore; add it before committing.",
            file=sys.stderr,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8", newline="\n")
    size_bytes = out_path.stat().st_size
    note = " (overwrote existing file)" if existed else ""
    print(f"OK: wrote {out_path} ({size_bytes} bytes){note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
