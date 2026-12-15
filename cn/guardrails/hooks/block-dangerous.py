#!/usr/bin/env python3
"""
Cross-platform PreToolUse Hook - Destructive Command Speed Bump (Zero-Dependency Engine).

Inspects shell commands using a lightweight lexer (handling nested/escaped quotes,
comments, heredocs, command separators, subshells, PowerShell scriptblocks/arrays/
EncodedCommand, SQL stdin/pipes, path normalization, and common wrappers) so everyday
commands (git commit messages, echo, grep, heredocs, Python/Node assertions, URLs,
-WhatIf dry runs, git restore --staged, git checkout -p, dd of=/dev/null) pass cleanly
while accidental destructive patterns exit with code 2.

Usage:
  Claude Code stdin JSON:
    python block-dangerous.py < payload.json
  Self-test:
    python block-dangerous.py --test "rm -rf *.py"
  Dialect hint (auto | ps | sh):
    python block-dangerous.py --dialect sh --test "rm -rf *.py"
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from dataclasses import dataclass

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8-sig", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


MAX_NESTING_DEPTH = 8


@dataclass
class Token:
    raw: str
    value: str
    quoted: bool = False
    is_op: bool = False


DANGEROUS_TARGETS = {
    "/", "//", "/*", "\\", "\\\\",
    ".", "./", ".\\", "..", "../", "..\\",
    "~", "~/", "~\\",
    "$home", "$home/", "$home\\", "${home}", "${home}/", "${home}\\",
    "$pwd", "$pwd/", "$pwd\\", "${pwd}", "${pwd}/", "${pwd}\\",
    "$(pwd)", "`pwd`",
    "$env:userprofile", "$env:userprofile\\", "$env:userprofile/",
    "$env:systemdrive", "$env:systemdrive\\", "$env:systemdrive/",
    "$env:home", "$env:home\\", "$env:home/",
    "%userprofile%", "%userprofile%\\", "%systemdrive%", "%systemdrive%\\",
}

DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:[\\/]*$")
TILDE_USER_ROOT_RE = re.compile(r"^~[A-Za-z0-9_.-]*(?:[\\/]+(?:\.\.?[\\/]*)*)?$")
VAR_ROOT_RE = re.compile(
    r"^(?:\$(?:HOME|PWD|env:USERPROFILE|env:SystemDrive|env:HOME)|\$\{(?:HOME|PWD)\}|%(?:USERPROFILE|SystemDrive)%|\$\(\s*pwd\s*\)|`\s*pwd\s*`)(?:[\\/]+(?:\.\.?[\\/]*)*)?$",
    re.IGNORECASE,
)

SQL_CLIENTS = {
    "psql", "mysql", "mariadb", "sqlite3", "sqlcmd",
    "clickhouse-client", "mongosh", "duckdb", "isql", "osql", "cockroach",
}

SHELL_INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "pwsh", "powershell"}

NON_SQL_COMMANDS = {
    "echo", "printf", "write-output", "write-host", "write-verbose", "write-warning",
    "grep", "egrep", "fgrep", "rg", "ag", "ack", "select-string", "sls",
    "git", "curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
    "python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php",
    "pytest", "jest", "vitest", "mocha", "npm", "pnpm", "yarn", "npx",
    "cargo", "go", "rustc", "javac", "java", "mvn", "gradle",
    "cat", "head", "tail", "less", "more", "sed", "awk", "sort", "uniq", "wc", "tr", "cut",
    "cd", "pushd", "popd", "pwd", "ls", "dir", "get-childitem", "gci",
    "mkdir", "md", "touch", "cp", "copy", "copy-item", "mv", "move", "move-item",
    "test", "[", "[[", "true", "false", "export", "set", "unset", "alias",
}

SQL_DROP_RE = re.compile(r"\bDROP\s+(?:TABLE|DATABASE|SCHEMA)\b", re.IGNORECASE)
SQL_TRUNCATE_RE = re.compile(
    r"\bTRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?[`\"'\[]?[A-Za-z_][A-Za-z0-9_.$]*",
    re.IGNORECASE,
)

# Wrappers and option flags that consume a following value argument
WRAPPER_VALUE_FLAGS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group", "--chdir"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "command": set(),
    "time": {"-f", "-o", "--format", "--output"},
    "nohup": set(),
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "setsid": set(),
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "ionice": {"-c", "-n", "-p", "-P", "-u"},
    "chrt": {"-p"},
    "taskset": {"-c"},
    "strace": {"-e", "-o", "-p", "-s", "-u"},
    "busybox": set(),
}

SSH_VALUE_FLAGS = {
    "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L",
    "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
}

WSL_VALUE_FLAGS = {"-d", "--distribution", "-u", "--user", "--cd", "--shell-type"}

GIT_GLOBAL_VALUE_FLAGS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
    "--config-env", "--exec-path",
}

XARGS_VALUE_FLAGS = {
    "-a", "-d", "-E", "-e", "-I", "-L", "-l", "-n", "-P", "-s",
    "--arg-file", "--delimiter", "--eof", "--replace", "--max-lines",
    "--max-args", "--max-procs", "--max-chars",
}

CONTROL_KEYWORDS = {"if", "then", "elif", "else", "fi", "do", "done", "for", "while", "until", "case", "in", "!", "time"}

PS_HINT_RE = re.compile(
    r"(?i)(?:^|[\s;&|({])(?:remove-item|ri|del|erase|rd|rmdir|get-childitem|gci|foreach-object|iex|invoke-expression|powershell|pwsh|cmd)\b"
    r"|\$env:"
    r"|[A-Za-z]:\\"
    r"|-(?:recurse|literalpath|encodedcommand|enc|whatif)\b"
    r"|@\(",
)


def extract_command(raw_stdin: str) -> str:
    """Extract command string from Claude Code JSON stdin or fall back safely."""
    raw_stdin = raw_stdin.lstrip("\ufeff")
    text = raw_stdin.strip()
    if not text:
        return ""
    try:
        obj = json.loads(raw_stdin)
    except json.JSONDecodeError:
        if text.startswith("{"):
            m = re.search(r'"command"\s*:\s*"((?:\\.|[^"\\])*)', raw_stdin, re.DOTALL)
            if m:
                frag = m.group(1)
                try:
                    return json.loads('"' + frag + '"')
                except Exception:
                    return frag.replace('\\"', '"').replace("\\n", "\n")
            return ""
        return raw_stdin

    if isinstance(obj, dict):
        tool_input = obj.get("tool_input")
        if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
            return tool_input["command"]
        if isinstance(obj.get("command"), str):
            return obj["command"]
    return ""


def strip_heredocs(text: str) -> tuple[str, list[tuple[str, str]]]:
    """
    Replace heredoc bodies with empty lines so documentation/fixture content is not executed,
    while returning (header_line, body) tuples so SQL clients and shell interpreters feeding
    via heredoc are still inspected.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    entries: list[tuple[str, str]] = []
    i = 0
    heredoc_re = re.compile(r"<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))")

    while i < len(lines):
        line = lines[i]
        out.append(line)
        delimiters: list[tuple[str, bool]] = []
        in_sq = False
        in_dq = False
        j = 0
        while j < len(line):
            ch = line[j]
            if ch == "\\" and in_dq and j + 1 < len(line):
                j += 2
                continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif not in_sq and not in_dq:
                if ch == "#" and (j == 0 or line[j - 1].isspace()):
                    break
                if line[j : j + 2] == "<<" and (j + 2 >= len(line) or line[j + 2] != "<"):
                    m = heredoc_re.match(line, j)
                    if m:
                        delim = m.group(1) or m.group(2) or m.group(3)
                        strip_tabs = line[j : j + 3] == "<<-"
                        delimiters.append((delim, strip_tabs))
                        j = m.end()
                        continue
            j += 1

        i += 1
        for delim, strip_tabs in delimiters:
            body_lines: list[str] = []
            while i < len(lines):
                raw_ln = lines[i]
                candidate = raw_ln.rstrip("\r\n")
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                i += 1
                if candidate == delim:
                    break
                body_lines.append(raw_ln)
            entries.append((line, "".join(body_lines)))
    return "".join(out), entries


def _decode_ansi_c_body(body: str) -> str:
    """Decode common POSIX $'...' ANSI-C escapes (e.g., $'/', $'\\x2f', $'\\057')."""
    out: list[str] = []
    i = 0
    n = len(body)
    simple = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            nxt = body[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "x" and i + 3 < n:
                hx = body[i + 2 : i + 4]
                if re.fullmatch(r"[0-9a-fA-F]{2}", hx):
                    out.append(chr(int(hx, 16)))
                    i += 4
                    continue
            if nxt in "01234567":
                m = re.match(r"[0-7]{1,3}", body[i + 1 : i + 4])
                if m:
                    out.append(chr(int(m.group(0), 8)))
                    i += 1 + len(m.group(0))
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_balanced(text: str, start: int, open_ch: str, close_ch: str, ps_mode: bool = False) -> tuple[str, int]:
    """Extract content inside balanced delimiters starting just after open_ch."""
    depth = 1
    i = start
    n = len(text)
    in_sq = False
    in_dq = False
    while i < n and depth > 0:
        ch = text[i]
        if not ps_mode and ch == "\\" and in_dq and i + 1 < n:
            i += 2
            continue
        if ps_mode and ch == "`" and in_dq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start:i], i + 1
        i += 1
    return text[start:n], n


def tokenize_shell(text: str, ps_mode: bool = False) -> tuple[list[list[Token]], list[str], list[str]]:
    """
    Tokenize shell command into segments separated by ;, &&, ||, |, newlines.
    Returns (segments, segment_separators_before, nested_subcommands).
    Properly handles single/double quotes (including multi-line and PS backslash paths),
    ANSI-C $'...' quoting, comments, $(...) and backtick substitutions, subshell/array
    grouping () / @() and scriptblocks {}.
    """
    segments: list[list[Token]] = []
    seps_before: list[str] = []
    nested: list[str] = []

    cur_seg: list[Token] = []
    cur_sep = ""
    buf_val: list[str] = []
    buf_raw: list[str] = []
    tok_quoted = False
    in_tok = False

    def flush_tok() -> None:
        nonlocal tok_quoted, in_tok
        if in_tok:
            cur_seg.append(Token(raw="".join(buf_raw), value="".join(buf_val), quoted=tok_quoted))
            buf_val.clear()
            buf_raw.clear()
            tok_quoted = False
            in_tok = False

    def flush_seg(next_sep: str) -> None:
        nonlocal cur_sep
        flush_tok()
        if cur_seg:
            segments.append(list(cur_seg))
            seps_before.append(cur_sep)
            cur_seg.clear()
        cur_sep = next_sep

    i = 0
    n = len(text)
    in_sq = False
    in_dq = False

    while i < n:
        ch = text[i]

        if in_sq:
            buf_raw.append(ch)
            if ps_mode and ch == "'" and i + 1 < n and text[i + 1] == "'":
                buf_val.append("'")
                buf_raw.append("'")
                i += 2
                continue
            if ch == "'":
                in_sq = False
            else:
                buf_val.append(ch)
            i += 1
            continue

        if in_dq:
            buf_raw.append(ch)
            if not ps_mode and ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\", "$", "`", "\n"):
                nxt = text[i + 1]
                buf_raw.append(nxt)
                if nxt != "\n":
                    buf_val.append(nxt)
                i += 2
                continue
            if ps_mode and ch == "`" and i + 1 < n:
                nxt = text[i + 1]
                buf_raw.append(nxt)
                buf_val.append(nxt)
                i += 2
                continue
            if ps_mode and ch == '"' and i + 1 < n and text[i + 1] == '"':
                buf_raw.append('"')
                buf_val.append('"')
                i += 2
                continue
            if ch == '"':
                in_dq = False
                i += 1
                continue
            # Extract $(...) command substitution inside double quotes
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                sub, end_idx = _extract_balanced(text, i + 2, "(", ")", ps_mode=ps_mode)
                nested.append(sub)
                buf_val.append(text[i:end_idx])
                buf_raw.append(text[i + 1 : end_idx])
                i = end_idx
                continue
            if not ps_mode and ch == "`":
                end_idx = text.find("`", i + 1)
                if end_idx != -1:
                    nested.append(text[i + 1 : end_idx])
                    buf_val.append(text[i : end_idx + 1])
                    buf_raw.append(text[i + 1 : end_idx + 1])
                    i = end_idx + 1
                    continue
            buf_val.append(ch)
            i += 1
            continue

        # Outside quotes
        if ch in ("\r", "\n"):
            flush_seg("\n")
            i += 1
            continue

        if ch in (" ", "\t"):
            flush_tok()
            i += 1
            continue

        # Comment outside quotes at token boundary
        if ch == "#" and not in_tok:
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue

        # ANSI-C quoting $'...' (recognized in all dialects so `rm -rf $'/'` is never missed)
        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "'":
                    break
                j += 1
            body = text[i + 2 : j]
            in_tok = True
            tok_quoted = True
            buf_raw.append(text[i : min(j + 1, n)])
            buf_val.append(_decode_ansi_c_body(body))
            i = j + 1 if j < n else n
            continue

        # Backslash escape outside quotes (POSIX style; preserve Windows path backslashes in ps_mode)
        if not ps_mode and ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            in_tok = True
            buf_raw.append(ch)
            buf_raw.append(nxt)
            buf_val.append(nxt)
            i += 2
            continue

        if ch == "'":
            in_sq = True
            in_tok = True
            tok_quoted = True
            buf_raw.append(ch)
            i += 1
            continue

        if ch == '"':
            in_dq = True
            in_tok = True
            tok_quoted = True
            buf_raw.append(ch)
            i += 1
            continue

        # Command substitution $(...)
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            sub, end_idx = _extract_balanced(text, i + 2, "(", ")", ps_mode=ps_mode)
            nested.append(sub)
            in_tok = True
            buf_val.append(text[i:end_idx])
            buf_raw.append(text[i:end_idx])
            i = end_idx
            continue

        # PowerShell array subexpression @(...)
        if ps_mode and ch == "@" and i + 1 < n and text[i + 1] == "(":
            sub, end_idx = _extract_balanced(text, i + 2, "(", ")", ps_mode=True)
            nested.append(sub)
            flush_tok()
            cur_seg.append(Token(raw="@(" + sub + ")", value="@(" + sub + ")"))
            i = end_idx
            continue

        # Backtick substitution (POSIX)
        if not ps_mode and ch == "`":
            end_idx = text.find("`", i + 1)
            if end_idx != -1:
                nested.append(text[i + 1 : end_idx])
                in_tok = True
                buf_val.append(text[i : end_idx + 1])
                buf_raw.append(text[i : end_idx + 1])
                i = end_idx + 1
                continue

        # Operators: &&, ||, ;, |
        if text[i : i + 2] in ("&&", "||"):
            flush_seg(text[i : i + 2])
            i += 2
            continue

        if ch in (";", "|"):
            flush_seg(ch)
            i += 1
            continue

        # PowerShell call operator `& cmd` at start of segment vs background `&`
        if ch == "&":
            if not cur_seg and not in_tok:
                cur_seg.append(Token(raw="&", value="&", is_op=True))
                i += 1
                continue
            if (in_tok and buf_val and buf_val[-1] == ">") or (i + 1 < n and text[i + 1] == ">"):
                in_tok = True
                buf_raw.append(ch)
                buf_val.append(ch)
                i += 1
                continue
            flush_seg("&")
            i += 1
            continue

        # Subshell / parenthesized expression `(...)`
        if ch == "(" and not in_tok:
            sub, end_idx = _extract_balanced(text, i + 1, "(", ")", ps_mode=ps_mode)
            if not cur_seg:
                nested.append(sub)
            else:
                # Could be PS grouping argument like Remove-Item -Recurse -Force ('C:\') or if ($true)
                cur_seg.append(Token(raw="(" + sub + ")", value="(" + sub + ")"))
                if ps_mode:
                    nested.append(sub)
            i = end_idx
            continue

        # Brace group `{ ...; }` or PS scriptblock `{ ... }` (e.g. `& { Remove-Item ... }`, `if ($true) { ... }`)
        if ch == "{" and not in_tok:
            sub, end_idx = _extract_balanced(text, i + 1, "{", "}", ps_mode=ps_mode)
            if sub.strip():
                nested.append(sub)
            if cur_seg:
                cur_seg.append(Token(raw="{" + sub + "}", value=sub))
            i = end_idx
            continue

        in_tok = True
        buf_raw.append(ch)
        buf_val.append(ch)
        i += 1

    flush_seg("")
    return segments, seps_before, nested


def normalize_cmd_name(token: str) -> str:
    """Normalize command executable name: strip path prefix, backslashes, and .exe/.cmd/.bat."""
    name = token.strip()
    if "/" in name or "\\" in name:
        if re.match(r"^(?:[a-zA-Z]:|\.{1,2}[\\/]|[\\/])", name) or "/" in name:
            name = re.split(r"[\\/]", name)[-1]
        else:
            name = name.replace("\\", "")
    low = name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if low.endswith(ext) and len(low) > len(ext):
            low = low[: -len(ext)]
            break
    return low


def normalize_path_lexical(path: str) -> str:
    """Lexically normalize slashes, `.` and `..` without touching filesystem."""
    p = path.replace("\\", "/")
    drive = ""
    if len(p) >= 2 and p[0].isalpha() and p[1] == ":":
        drive = p[:2].lower()
        p = p[2:]
    is_abs = p.startswith("/")
    parts = [seg for seg in p.split("/") if seg != ""]
    stack: list[str] = []
    for seg in parts:
        if seg == ".":
            continue
        if seg == "..":
            if stack and stack[-1] != "..":
                stack.pop()
            elif not is_abs:
                stack.append("..")
        else:
            stack.append(seg)
    if drive:
        if not stack:
            return drive + "/"
        return drive + ("/" if is_abs else "") + "/".join(stack)
    if is_abs:
        return "/" + "/".join(stack)
    return "/".join(stack) if stack else "."


def is_dangerous_target(path: str) -> bool:
    """Return True if path (after lexical normalization) points to root, drive root, home dir, cwd, or parent dir."""
    p = path.strip()
    if not p:
        return False
    if p.startswith("$'") and p.endswith("'") and len(p) >= 3:
        p = _decode_ansi_c_body(p[2:-1]).strip()
        if not p:
            return False
    low = p.lower()
    if low in DANGEROUS_TARGETS:
        return True
    if DRIVE_ROOT_RE.match(p):
        return True
    if set(p) <= {"/", "\\"}:
        return True
    if TILDE_USER_ROOT_RE.match(p):
        return True
    if VAR_ROOT_RE.match(p):
        return True
    norm = normalize_path_lexical(p)
    if norm in ("/", ".", ".."):
        return True
    if re.match(r"^[a-z]:/$", norm):
        return True
    return False


def expand_ps_expr_targets(token: Token) -> list[str]:
    """Unwrap PowerShell parenthesized / array expressions like ('C:\\') or @('C:\\', 'a') into candidate target strings."""
    v = token.value.strip()
    if (v.startswith("@(") and v.endswith(")")) or (v.startswith("(") and v.endswith(")")):
        inner = v[2:-1] if v.startswith("@(") else v[1:-1]
        items: list[str] = []
        # Split on commas outside quotes
        cur: list[str] = []
        in_sq = in_dq = False
        for ch in inner:
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif ch == "," and not in_sq and not in_dq:
                items.append("".join(cur).strip())
                cur.clear()
                continue
            cur.append(ch)
        if cur:
            items.append("".join(cur).strip())
        out: list[str] = []
        for it in items:
            it = it.strip()
            if len(it) >= 2 and ((it[0] == "'" and it[-1] == "'") or (it[0] == '"' and it[-1] == '"')):
                it = it[1:-1]
            if it:
                out.append(it)
        return out if out else [v]
    return [v]


def resolve_var_value(val: str, var_map: dict[str, str]) -> str:
    """Resolve simple $var / ${var} references against tracked assignments in the same command."""
    if not var_map or "$" not in val:
        return val
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", val.strip())
    if m and m.group(1) in var_map:
        return var_map[m.group(1)]

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return var_map.get(name, match.group(0))

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", _sub, val)


def is_ps_recurse_flag(arg: str) -> bool:
    low = arg.lower()
    return low in ("-r", "-re", "-rec", "-recu", "-recur", "-recurs", "-recurse")


def is_ps_encoded_flag(arg: str) -> bool:
    low = arg.lower()
    return low in (
        "-e", "-ec", "-en", "-enc", "-enco", "-encod", "-encode", "-encoded",
        "-encodedc", "-encodedco", "-encodedcom", "-encodedcomm",
        "-encodedcomma", "-encodedcomman", "-encodedcommand",
    )


def decode_ps_encoded_command(b64: str) -> str | None:
    """Decode PowerShell -EncodedCommand (UTF-16LE Base64, with UTF-8 fallback)."""
    s = b64.strip()
    if not s:
        return None
    pad = (-len(s)) % 4
    try:
        raw = base64.b64decode(s + ("=" * pad), validate=True)
    except Exception:
        return None
    if len(raw) >= 2 and len(raw) % 2 == 0:
        try:
            decoded = raw.decode("utf-16-le")
            if decoded.strip():
                return decoded
        except Exception:
            pass
    try:
        decoded = raw.decode("utf-8")
        if decoded.strip():
            return decoded
    except Exception:
        pass
    return None


def strip_prefixes(tokens: list[Token], var_map: dict[str, str] | None = None) -> list[Token]:
    """Strip leading env assignments, control keywords, call operator &, and wrappers."""
    idx = 0
    n = len(tokens)
    env_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

    while idx < n:
        val = tokens[idx].value
        low = normalize_cmd_name(val)

        if val == "&" and tokens[idx].is_op:
            idx += 1
            continue
        if not tokens[idx].quoted:
            m_env = env_re.match(val)
            if m_env:
                if var_map is not None:
                    var_map[m_env.group(1)] = m_env.group(2)
                idx += 1
                continue
        if not tokens[idx].quoted and low in CONTROL_KEYWORDS:
            if low in ("for", "case"):
                return []
            idx += 1
            continue
        if low in WRAPPER_VALUE_FLAGS:
            val_flags = WRAPPER_VALUE_FLAGS[low]
            idx += 1
            while idx < n:
                arg = tokens[idx].value
                if arg == "--":
                    idx += 1
                    break
                if arg.startswith("-") and len(arg) > 1:
                    idx += 1
                    if arg in val_flags and idx < n:
                        idx += 1
                    continue
                if low == "env":
                    m_env = env_re.match(arg)
                    if m_env:
                        if var_map is not None:
                            var_map[m_env.group(1)] = m_env.group(2)
                        idx += 1
                        continue
                break
            continue
        if low == "timeout":
            idx += 1
            while idx < n and tokens[idx].value.startswith("-"):
                flag = tokens[idx].value
                idx += 1
                if flag in ("-k", "-s", "--kill-after", "--signal") and idx < n:
                    idx += 1
            if idx < n:
                idx += 1  # duration
            continue
        break

    return tokens[idx:]


def check_segment(
    tokens: list[Token],
    sep_before: str,
    dialect: str,
    depth: int,
    var_map: dict[str, str],
) -> str | None:
    """Inspect a single normalized command segment. Return block reason or None."""
    # Record PowerShell variable assignment: $d = 'C:\'
    if (
        len(tokens) >= 3
        and not tokens[0].quoted
        and tokens[0].value.startswith("$")
        and tokens[1].value == "="
    ):
        vname = tokens[0].value[1:]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", vname):
            var_map[vname] = tokens[2].value
            return None

    norm = strip_prefixes(tokens, var_map=var_map)
    if not norm:
        return None

    cmd = normalize_cmd_name(norm[0].value)
    args = norm[1:]
    arg_vals = [t.value for t in args]
    ps_enabled = dialect in ("ps", "auto")

    # 1. Pipeline into PowerShell delete cmdlets or ForEach-Object { Remove-Item ... }
    if sep_before == "|" and ps_enabled:
        if cmd in ("remove-item", "ri", "del", "erase", "rd", "rmdir"):
            if not any(a.lower() in ("-whatif", "-wi") for a in arg_vals):
                return "pipeline-remove-item"
        if cmd in ("foreach-object", "foreach", "%"):
            joined_sb = " ".join(arg_vals)
            if re.search(r"(?i)\b(Remove-Item|ri|del|erase|rm)\b", joined_sb) and not re.search(r"(?i)-whatif\b", joined_sb):
                return "pipeline-remove-item"

    # 2. Inline shell / remote / privilege wrappers:
    #    bash -c/-xc, sh -c, eval, iex/Invoke-Expression, powershell -c/-EncodedCommand, cmd /c, su -c, wsl, ssh
    inner_cmds: list[tuple[str, str]] = []
    if cmd in ("sh", "bash", "zsh", "dash", "ksh", "ash"):
        for i, a in enumerate(arg_vals):
            if (a == "--command" or re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a)) and i + 1 < len(arg_vals):
                inner_cmds.append((arg_vals[i + 1], "sh"))
                if dialect == "ps" and i + 2 < len(arg_vals):
                    inner_cmds.append((" ".join(arg_vals[i + 1 :]), "sh"))
                break
    elif cmd == "eval" and arg_vals:
        inner_cmds.append((" ".join(arg_vals), "sh"))
    elif ps_enabled and cmd in ("iex", "invoke-expression") and arg_vals:
        inner_cmds.append((" ".join(arg_vals), "ps"))
    elif cmd in ("powershell", "pwsh"):
        for i, a in enumerate(arg_vals):
            low_a = a.lower()
            if is_ps_encoded_flag(low_a) and i + 1 < len(arg_vals):
                decoded = decode_ps_encoded_command(arg_vals[i + 1])
                if decoded is None:
                    return "powershell-encoded-command"
                inner_cmds.append((decoded, "ps"))
                break
            if low_a in ("-c", "-co", "-com", "-comm", "-comma", "-comman", "-command") and i + 1 < len(arg_vals):
                inner_cmds.append((" ".join(arg_vals[i + 1 :]), "ps"))
                break
    elif cmd == "cmd":
        for i, a in enumerate(arg_vals):
            if a.lower() in ("/c", "/k") and i + 1 < len(arg_vals):
                inner_cmds.append((" ".join(arg_vals[i + 1 :]), "ps"))
                break
    elif cmd == "su":
        for i, a in enumerate(arg_vals):
            if a in ("-c", "--command") and i + 1 < len(arg_vals):
                inner_cmds.append((arg_vals[i + 1], "sh"))
                break
    elif cmd == "wsl":
        i = 0
        while i < len(arg_vals):
            a = arg_vals[i]
            if a in ("--", "-e", "--exec"):
                i += 1
                break
            if a in WSL_VALUE_FLAGS:
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            break
        if i < len(arg_vals):
            inner_cmds.append((" ".join(arg_vals[i:]), "sh"))
    elif cmd == "ssh":
        i = 0
        while i < len(arg_vals):
            a = arg_vals[i]
            if a == "--":
                i += 1
                break
            if a in SSH_VALUE_FLAGS:
                i += 2
                continue
            if a.startswith("-") and len(a) > 1:
                i += 1
                continue
            break
        # arg_vals[i] is destination host; anything after is the remote command
        if i + 1 < len(arg_vals):
            inner_cmds.append((" ".join(arg_vals[i + 1 :]), "sh"))

    if inner_cmds:
        if depth >= MAX_NESTING_DEPTH:
            return "nesting-depth-exceeded"
        for inner_cmd, inner_dialect in inner_cmds:
            reason = inspect_command(inner_cmd, dialect=inner_dialect, depth=depth + 1)
            if reason:
                return reason

    # 3. Delete commands: rm / rmdir / shred / Remove-Item / ri / del / erase / rd
    delete_cmds = {"rm", "rmdir", "shred"}
    if ps_enabled:
        delete_cmds |= {"remove-item", "ri", "del", "erase", "rd"}

    if cmd in delete_cmds:
        # PowerShell dry-run flag -WhatIf / -wi is safe
        if ps_enabled and cmd in ("remove-item", "ri", "del", "erase", "rd", "rmdir"):
            if any(not t.quoted and t.value.lower() in ("-whatif", "-wi") for t in args):
                return None

        has_recurse = False
        is_literal_path = False
        after_dd = False
        targets: list[Token] = []
        i = 0
        while i < len(args):
            t = args[i]
            v = t.value
            low = v.lower()
            if not after_dd and v == "--":
                after_dd = True
                i += 1
                continue
            if not after_dd and not t.quoted:
                if cmd in ("rd", "rmdir", "del", "erase") and re.match(r"^/[a-zA-Z]$", v):
                    if low == "/s":
                        has_recurse = True
                    i += 1
                    continue
                if low in ("-literalpath", "-lp"):
                    is_literal_path = True
                    i += 1
                    if i < len(args):
                        targets.append(args[i])
                        i += 1
                    continue
                if low in ("-path",):
                    i += 1
                    if i < len(args):
                        targets.append(args[i])
                        i += 1
                    continue
                if is_ps_recurse_flag(v) or low == "--recursive":
                    has_recurse = True
                    i += 1
                    continue
                if v.startswith("--"):
                    if low == "--recursive":
                        has_recurse = True
                    i += 1
                    continue
                if v.startswith("-") and len(v) > 1:
                    if "r" in low[1:]:
                        has_recurse = True
                    i += 1
                    continue
            targets.append(t)
            i += 1

        # Expand PowerShell arrays/parentheses and tracked variables
        resolved_targets: list[str] = []
        for t in targets:
            for item in expand_ps_expr_targets(t):
                resolved_targets.append(resolve_var_value(item, var_map))

        if not is_literal_path:
            for rt in resolved_targets:
                if "*" in rt or "?" in rt:
                    return "wildcard-delete"

        if has_recurse:
            for rt in resolved_targets:
                if is_dangerous_target(rt):
                    return "recurse-root" if cmd in ("remove-item", "ri", "rd", "rmdir", "del", "erase") and ps_enabled else "rm-root-or-cwd"

    # 4. find -delete / find -exec rm / find -exec sh -c '...'
    if cmd == "find":
        i = 0
        while i < len(arg_vals):
            a = arg_vals[i]
            if a == "-delete":
                return "find-delete"
            if a in ("-exec", "-execdir") and i + 1 < len(arg_vals):
                exec_cmd = normalize_cmd_name(arg_vals[i + 1])
                if exec_cmd in ("rm", "rmdir", "remove-item", "del", "erase"):
                    return "find-delete"
                # Collect tokens until ';' or '+'
                end_j = i + 2
                while end_j < len(arg_vals) and arg_vals[end_j] not in (";", "+"):
                    end_j += 1
                sub_args = arg_vals[i + 1 : end_j]
                if exec_cmd in SHELL_INTERPRETERS or exec_cmd in ("busybox", "cmd"):
                    if depth >= MAX_NESTING_DEPTH:
                        return "nesting-depth-exceeded"
                    # Direct inspect for `-c '...'` or sub-command
                    for k_idx, sa in enumerate(sub_args):
                        if (sa == "--command" or re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", sa)) and k_idx + 1 < len(sub_args):
                            sub_body = sub_args[k_idx + 1]
                            # Replace "$@" / "$1" with dummy placeholder `*.__find__` so `rm "$@"` is caught as find-delete
                            if re.search(r"\b(rm|rmdir|remove-item|del|erase)\b", sub_body, re.IGNORECASE):
                                return "find-delete"
                            reason = inspect_command(sub_body, dialect="sh", depth=depth + 1)
                            if reason:
                                return reason
                    reason = inspect_command(" ".join(sub_args), dialect="sh", depth=depth + 1)
                    if reason:
                        return reason
                i = end_j
            i += 1

    # 5. xargs rm / xargs sh -c '...'
    if cmd == "xargs":
        i = 0
        while i < len(arg_vals):
            a = arg_vals[i]
            if a == "--":
                i += 1
                break
            if a.startswith("-") and len(a) > 1:
                i += 1
                if a in XARGS_VALUE_FLAGS and i < len(arg_vals):
                    i += 1
                continue
            break
        if i < len(arg_vals):
            target_cmd = normalize_cmd_name(arg_vals[i])
            if target_cmd in ("rm", "rmdir", "remove-item", "del", "erase"):
                return "xargs-rm"
            if target_cmd in SHELL_INTERPRETERS or target_cmd in ("busybox", "cmd"):
                sub_args = arg_vals[i:]
                for k_idx, sa in enumerate(sub_args):
                    if (sa == "--command" or re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", sa)) and k_idx + 1 < len(sub_args):
                        sub_body = sub_args[k_idx + 1]
                        if re.search(r"\b(rm|rmdir|remove-item|del|erase)\b", sub_body, re.IGNORECASE):
                            return "xargs-rm"
                        if depth >= MAX_NESTING_DEPTH:
                            return "nesting-depth-exceeded"
                        reason = inspect_command(sub_body, dialect="sh", depth=depth + 1)
                        if reason:
                            return reason

    # 6. Destructive Git (skip global flags while checking -c alias/hook execution!)
    if cmd == "git":
        i = 0
        while i < len(arg_vals):
            a = arg_vals[i]
            if a == "-c" and i + 1 < len(arg_vals):
                cfg = arg_vals[i + 1]
                if "=" in cfg:
                    ckey, cval = cfg.split("=", 1)
                    ckey_low = ckey.strip().lower()
                    cval_s = cval.strip()
                    if ckey_low.startswith("alias.") and cval_s.startswith("!"):
                        return "git-config-exec"
                    if ckey_low in ("core.fsmonitor", "core.sshcommand", "diff.external", "credential.helper") and cval_s:
                        if cval_s.startswith("!") or inspect_command(cval_s, dialect=dialect, depth=depth + 1):
                            return "git-config-exec"
                i += 2
                continue
            if a in GIT_GLOBAL_VALUE_FLAGS:
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            break
        if i < len(arg_vals):
            sub = arg_vals[i].lower()
            sargs = arg_vals[i + 1 :]
            if sub == "reset" and any(a == "--hard" for a in sargs):
                return "git-reset-hard"
            if sub == "clean":
                is_dry = any(a in ("-n", "--dry-run") or (a.startswith("-") and not a.startswith("--") and "n" in a[1:]) for a in sargs)
                has_f = any(a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]) for a in sargs)
                if has_f and not is_dry:
                    return "git-clean-force"
            if sub == "push":
                for a in sargs:
                    if a in ("--force", "--force=true", "--mirror"):
                        return "git-push-force"
                    if a in ("--delete", "-d"):
                        return "git-push-delete"
                    if a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
                        return "git-push-force"
            if sub == "switch":
                for a in sargs:
                    if a in ("-f", "--force", "--discard-changes"):
                        return "git-switch-force"
                    if a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
                        return "git-switch-force"
            if sub == "checkout":
                is_patch = any(a in ("-p", "--patch") for a in sargs)
                has_force = any(a in ("-f", "--force") or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]) for a in sargs)
                if has_force:
                    return "git-checkout-force"
                if not is_patch:
                    for a in sargs:
                        if a in (".", "./", ".\\", ":/", ":"):
                            return "git-discard-all"
            if sub == "restore":
                has_staged = any(a in ("--staged", "-S") for a in sargs)
                has_worktree = any(a in ("--worktree", "-W") for a in sargs)
                is_patch = any(a in ("-p", "--patch") for a in sargs)
                # `git restore --staged .` only unstages index without discarding worktree
                if (not has_staged or has_worktree) and not is_patch:
                    for a in sargs:
                        if a in (".", "./", ".\\", ":/", ":"):
                            return "git-discard-all"
            if sub == "stash" and sargs and sargs[0].lower() in ("clear", "drop"):
                return "git-stash-drop"
            if sub == "branch":
                has_D = any(a == "-D" for a in sargs)
                has_del = any(a in ("-d", "--delete") or (a.startswith("-") and not a.startswith("--") and "d" in a[1:]) for a in sargs)
                has_f = any(a in ("-f", "--force") or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]) for a in sargs)
                if has_D or (has_del and has_f):
                    return "git-branch-force-delete"

    # 7. Destructive IaC (terraform / tofu)
    if cmd in ("terraform", "tofu") and arg_vals:
        sub = arg_vals[0].lower()
        if sub == "destroy":
            return "terraform-destroy"
        if sub == "apply" and any(a in ("-destroy", "--destroy") for a in arg_vals[1:]):
            return "terraform-destroy"

    # 8. Disk wipe / format / chmod -R /
    if cmd.startswith("mkfs"):
        return "disk-format"
    if cmd == "format" and any(DRIVE_ROOT_RE.match(a) for a in arg_vals):
        return "disk-format"
    if cmd == "dd":
        for a in arg_vals:
            low_a = a.lower()
            if low_a.startswith("of=/dev/") and low_a != "of=/dev/null":
                return "disk-wipe"
    if cmd == "chmod":
        has_r = any(a in ("-R", "--recursive") or (a.startswith("-") and not a.startswith("--") and "R" in a[1:]) for a in arg_vals)
        if has_r and any(is_dangerous_target(a) or a == "/*" for a in arg_vals):
            return "chmod-root"

    # 9. Destructive SQL (evaluated strictly per-segment, skipping non-SQL commands)
    if cmd not in NON_SQL_COMMANDS:
        seg_text = " ".join(t.value for t in norm)
        if SQL_DROP_RE.search(seg_text):
            return "sql-drop"
        if SQL_TRUNCATE_RE.search(seg_text):
            return "sql-truncate"

    return None


def _check_pipeline_chains(
    segments: list[list[Token]],
    seps_before: list[str],
    dialect: str,
    depth: int,
) -> str | None:
    """Inspect multi-stage pipelines feeding into SQL clients or shell interpreters."""
    # Group contiguous `|` segments into pipeline chains
    chains: list[list[list[Token]]] = []
    cur_chain: list[list[Token]] = []
    for seg, sep in zip(segments, seps_before):
        if sep == "|":
            cur_chain.append(seg)
        else:
            if cur_chain:
                chains.append(cur_chain)
            cur_chain = [seg]
    if cur_chain:
        chains.append(cur_chain)

    for chain in chains:
        if len(chain) < 2:
            continue
        norm_cmds = [strip_prefixes(seg) for seg in chain]
        cmd_names = [normalize_cmd_name(s[0].value) if s else "" for s in norm_cmds]

        for idx in range(1, len(chain)):
            rhs_cmd = cmd_names[idx]
            upstream_segs = norm_cmds[:idx]
            upstream_names = cmd_names[:idx]

            # A. Pipe into SQL client: echo 'DROP TABLE...' | psql, cat schema.sql | psql
            if rhs_cmd in SQL_CLIENTS:
                upstream_text = " ".join(t.value for seg in upstream_segs for t in seg)
                if SQL_DROP_RE.search(upstream_text):
                    return "sql-drop"
                if SQL_TRUNCATE_RE.search(upstream_text):
                    return "sql-truncate"
                if any(u in ("cat", "head", "tail", "sed", "awk") for u in upstream_names):
                    # Piping an uninspected .sql file directly into a DB client
                    if re.search(r"\.sql\b", upstream_text, re.IGNORECASE):
                        return "sql-stdin-pipe"

            # B. Pipe into shell interpreter: echo 'rm -rf /' | sh, base64 -d | sh
            if rhs_cmd in SHELL_INTERPRETERS or rhs_cmd in ("eval", "iex", "invoke-expression"):
                has_b64_decode = any(
                    u == "base64" and any(t.value in ("-d", "-D", "--decode") for t in seg[1:])
                    for u, seg in zip(upstream_names, upstream_segs)
                )
                if has_b64_decode:
                    # Try static base64 decode from upstream echo/printf
                    decoded_any = False
                    for u, seg in zip(upstream_names, upstream_segs):
                        if u in ("echo", "printf") and len(seg) > 1:
                            b64_cand = "".join(t.value for t in seg[1:] if not t.value.startswith("-"))
                            try:
                                pad = (-len(b64_cand.strip())) % 4
                                raw = base64.b64decode(b64_cand.strip() + ("=" * pad))
                                text_dec = raw.decode("utf-8", errors="replace")
                                decoded_any = True
                                if depth >= MAX_NESTING_DEPTH:
                                    return "nesting-depth-exceeded"
                                reason = inspect_command(text_dec, dialect="sh", depth=depth + 1)
                                if reason:
                                    return reason
                            except Exception:
                                return "encoded-shell-pipe"
                    if not decoded_any:
                        return "encoded-shell-pipe"
                    # Even if static base64 decoded to non-matching, piping decoded base64 directly to sh is high risk
                    return "encoded-shell-pipe"

                # Direct `echo '...' | sh` or `printf '...' | bash`
                for u, seg in zip(upstream_names, upstream_segs):
                    if u in ("echo", "printf") and len(seg) > 1:
                        payload = " ".join(t.value for t in seg[1:] if not (t.value.startswith("-") and not t.quoted))
                        if payload.strip():
                            if depth >= MAX_NESTING_DEPTH:
                                return "nesting-depth-exceeded"
                            reason = inspect_command(
                                payload,
                                dialect=("ps" if rhs_cmd in ("pwsh", "powershell", "iex", "invoke-expression") else "sh"),
                                depth=depth + 1,
                            )
                            if reason:
                                return reason
    return None


def _inspect_single_pass(cmd: str, dialect: str, ps_mode: bool, depth: int) -> str | None:
    cleaned, heredoc_entries = strip_heredocs(cmd)

    # Check heredocs fed into SQL clients or shell interpreters
    for hdr, body in heredoc_entries:
        if not body.strip():
            continue
        hdr_segs, _, _ = tokenize_shell(hdr, ps_mode=ps_mode)
        hdr_cmds = []
        for seg in hdr_segs:
            norm = strip_prefixes(seg)
            if norm:
                hdr_cmds.append(normalize_cmd_name(norm[0].value))
        if any(c in SQL_CLIENTS for c in hdr_cmds):
            if SQL_DROP_RE.search(body):
                return "sql-drop"
            if SQL_TRUNCATE_RE.search(body):
                return "sql-truncate"
        if any(c in SHELL_INTERPRETERS for c in hdr_cmds):
            if depth >= MAX_NESTING_DEPTH:
                return "nesting-depth-exceeded"
            reason = inspect_command(body, dialect="sh", depth=depth + 1)
            if reason:
                return reason

    segments, seps_before, nested = tokenize_shell(cleaned, ps_mode=ps_mode)
    var_map: dict[str, str] = {}

    for seg, sep in zip(segments, seps_before):
        reason = check_segment(seg, sep, dialect=dialect, depth=depth, var_map=var_map)
        if reason:
            return reason

    pipe_reason = _check_pipeline_chains(segments, seps_before, dialect=dialect, depth=depth)
    if pipe_reason:
        return pipe_reason

    if nested:
        if depth >= MAX_NESTING_DEPTH:
            return "nesting-depth-exceeded"
        for sub in nested:
            reason = inspect_command(sub, dialect=dialect, depth=depth + 1)
            if reason:
                return reason

    return None


def inspect_command(cmd: str, dialect: str = "auto", depth: int = 0) -> str | None:
    """Analyze a full command string and return the first matched block reason, or None."""
    if not cmd:
        return None
    cmd = cmd.lstrip("\ufeff")
    if not cmd.strip():
        return None

    if dialect == "ps":
        return _inspect_single_pass(cmd, dialect="ps", ps_mode=True, depth=depth)
    if dialect == "sh":
        return _inspect_single_pass(cmd, dialect="sh", ps_mode=False, depth=depth)

    # dialect == "auto": run POSIX pass first; if PowerShell syntax/paths are present, also run ps_mode pass
    reason = _inspect_single_pass(cmd, dialect="auto", ps_mode=False, depth=depth)
    if reason:
        return reason
    if PS_HINT_RE.search(cmd):
        return _inspect_single_pass(cmd, dialect="ps", ps_mode=True, depth=depth)
    return None


def block_now(reason: str, original_cmd: str) -> int:
    preview = original_cmd if len(original_cmd) <= 300 else original_cmd[:300] + "... (truncated)"
    sys.stderr.write(f"BLOCKED BY GUARDRAIL: Destructive or wildcard command blocked ({reason})\n")
    sys.stderr.write(f"Command: {preview}\n")
    sys.stderr.write(
        "Safe alternative: Move unwanted files to _trash_box/ via exact paths, "
        "or recover via git stash / git revert.\n"
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreToolUse destructive command speed-bump hook.")
    parser.add_argument("--test", dest="test_cmd", default=None, help="Directly test a command string.")
    parser.add_argument(
        "--dialect",
        choices=("auto", "ps", "sh"),
        default="auto",
        help="Shell dialect hint (default: auto).",
    )
    args = parser.parse_args(argv)

    if args.test_cmd is not None:
        cmd = args.test_cmd
    else:
        raw = sys.stdin.read()
        cmd = extract_command(raw)

    reason = inspect_command(cmd, dialect=args.dialect)
    if reason:
        return block_now(reason, cmd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
