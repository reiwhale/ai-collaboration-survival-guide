#!/usr/bin/env bash
# PreToolUse (Bash) Hook - Destructive Command Speed Bump
#
# Delegates to the sibling zero-dependency Python lexer engine (block-dangerous.py)
# when a working python3/python runtime is available. If Python is absent OR exits
# with an unexpected error (e.g. broken interpreter / Windows Store alias rc=49/127),
# automatically falls back to a portable POSIX awk engine (BSD & GNU compatible)
# rather than failing open.
#
# Exit codes: 2 = blocked (reason written to stderr), 0 = allowed.
# Self-test:  bash block-dangerous.sh --test "rm -rf *.py"

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY_ENGINE="$SCRIPT_DIR/block-dangerous.py"

IS_TEST_MODE=0
TEST_CMD=""
RAW_STDIN=""
if [[ "${1:-}" == "--test" ]]; then
  IS_TEST_MODE=1
  TEST_CMD="${2:-}"
else
  RAW_STDIN="$(cat)"
fi

# Fast path: delegate to sibling Python engine when a working interpreter is available.
# Never fail-open if python exists but is broken (only accept rc=0, or rc=2 with BLOCKED BY GUARDRAIL).
if [[ "${GUARDRAIL_DISABLE_PYTHON:-0}" != "1" ]] && [[ -f "$PY_ENGINE" ]]; then
  for PY_CAND in python3 python; do
    if ! command -v "$PY_CAND" >/dev/null 2>&1; then
      continue
    fi
    PY_ERR_FILE="$(mktemp 2>/dev/null || echo "")"
    if [[ "$IS_TEST_MODE" -eq 1 ]]; then
      if [[ -n "$PY_ERR_FILE" ]]; then
        "$PY_CAND" -B "$PY_ENGINE" --dialect sh --test "$TEST_CMD" 2>"$PY_ERR_FILE"
        PY_RC=$?
      else
        "$PY_CAND" -B "$PY_ENGINE" --dialect sh --test "$TEST_CMD"
        PY_RC=$?
      fi
    else
      if [[ -n "$PY_ERR_FILE" ]]; then
        printf '%s' "$RAW_STDIN" | "$PY_CAND" -B "$PY_ENGINE" --dialect sh 2>"$PY_ERR_FILE"
        PY_RC=$?
      else
        printf '%s' "$RAW_STDIN" | "$PY_CAND" -B "$PY_ENGINE" --dialect sh
        PY_RC=$?
      fi
    fi

    if [[ "$PY_RC" -eq 0 ]]; then
      [[ -n "$PY_ERR_FILE" ]] && rm -f "$PY_ERR_FILE"
      exit 0
    fi
    if [[ "$PY_RC" -eq 2 ]]; then
      if [[ -z "$PY_ERR_FILE" ]] || grep -q "BLOCKED BY GUARDRAIL" "$PY_ERR_FILE" 2>/dev/null; then
        [[ -n "$PY_ERR_FILE" ]] && cat "$PY_ERR_FILE" >&2 && rm -f "$PY_ERR_FILE"
        exit 2
      fi
    fi
    [[ -n "$PY_ERR_FILE" ]] && rm -f "$PY_ERR_FILE"
  done
fi

# Portable fallback path (no working Python): uses jq + POSIX awk (works on macOS BSD & GNU)
CMD=""
if [[ "$IS_TEST_MODE" -eq 1 ]]; then
  CMD="$TEST_CMD"
else
  if command -v jq >/dev/null 2>&1; then
    CMD="$(printf '%s' "$RAW_STDIN" | jq -r '.tool_input.command // .command // empty' 2>/dev/null || true)"
    if [[ -z "$CMD" ]] && [[ "$RAW_STDIN" != \{* ]]; then
      CMD="$RAW_STDIN"
    elif [[ -z "$CMD" ]] && [[ "$RAW_STDIN" == \{* ]]; then
      # Handle truncated JSON fallback
      CMD="$(printf '%s' "$RAW_STDIN" | awk '
        BEGIN { text = "" }
        { text = (NR == 1 ? $0 : text "\n" $0) }
        END {
          if (match(text, /"command"[[:space:]]*:[[:space:]]*"([^"\\]|\\.)*/)) {
            s = substr(text, RSTART, RLENGTH)
            sub(/^"command"[[:space:]]*:[[:space:]]*"/, "", s)
            sub(/"$/, "", s)
            gsub(/\\"/, "\"", s)
            gsub(/\\n/, "\n", s)
            print s
          }
        }
      ')"
    fi
  else
    CMD="$(printf '%s' "$RAW_STDIN" | awk '
      BEGIN { text = "" }
      { text = (NR == 1 ? $0 : text "\n" $0) }
      END {
        if (text ~ /^[[:space:]]*\{/) {
          if (match(text, /"command"[[:space:]]*:[[:space:]]*"([^"\\]|\\.)*/)) {
            s = substr(text, RSTART, RLENGTH)
            sub(/^"command"[[:space:]]*:[[:space:]]*"/, "", s)
            sub(/"$/, "", s)
            gsub(/\\"/, "\"", s)
            gsub(/\\n/, "\n", s)
            print s
          }
        } else {
          print text
        }
      }
    ')"
  fi
fi

[[ -z "$CMD" ]] && exit 0

# Stream command via pipe (never <<< here-string, avoiding MSYS2 64KB deadlock) into POSIX awk
REASON="$(printf '%s\n' "$CMD" | awk '
  function strip_quotes(s,   out, i, c, in_sq, in_dq, n) {
    out = ""; in_sq = 0; in_dq = 0; n = length(s)
    for (i = 1; i <= n; i++) {
      c = substr(s, i, 1)
      if (in_sq) {
        if (c == "\047") { in_sq = 0; out = out "\047" }
      } else if (in_dq) {
        if (c == "\\" && i < n) { i++; continue }
        if (c == "\"") { in_dq = 0; out = out "\"" }
      } else {
        if (c == "\047") { in_sq = 1; out = out "\047" }
        else if (c == "\"") { in_dq = 1; out = out "\"" }
        else if (c == "#" && (i == 1 || substr(s, i - 1, 1) ~ /[[:space:]]/)) { break }
        else { out = out c }
      }
    }
    return out
  }

  function trim_prefix(s) {
    sub(/^[[:space:]]+/, "", s)
    while (s ~ /^([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+|(sudo|doas|env|command|time|nohup|nice|setsid|stdbuf|busybox|wsl)([[:space:]]+-[A-Za-z0-9-]+([[:space:]]+[^[:space:]]+)?)*[[:space:]]+|timeout[[:space:]]+(-[^[:space:]]+[[:space:]]+)*[^[:space:]]+[[:space:]]+|(if|then|elif|else|do)[[:space:]]+)/) {
      sub(/^([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+|(sudo|doas|env|command|time|nohup|nice|setsid|stdbuf|busybox|wsl)([[:space:]]+-[A-Za-z0-9-]+([[:space:]]+[^[:space:]]+)?)*[[:space:]]+|timeout[[:space:]]+(-[^[:space:]]+[[:space:]]+)*[^[:space:]]+[[:space:]]+|(if|then|elif|else|do)[[:space:]]+)/, "", s)
      sub(/^[[:space:]]+/, "", s)
    }
    return s
  }

  function is_danger_tok(tok,   t) {
    t = tolower(tok)
    gsub(/^["\047]+|["\047]+$/, "", t)
    if (t ~ /^\$\047.*\047$/) {
      sub(/^\$\047/, "", t); sub(/\047$/, "", t)
    }
    if (t == "") return 0
    if (t ~ /^([a-z]:[\/\\]*|[\/\\]+|\.[\/\\]*(\.\.?[\/\\]*)*|\.\.[\/\\]*(\.\.?[\/\\]*)*|~[a-z0-9_.-]*([\/\\]+(\.\.?[\/\\]*)*)?|\$\{?(home|pwd)\}?[\/\\]*(\.\.?[\/\\]*)*|\$\([[:space:]]*pwd[[:space:]]*\)|`[[:space:]]*pwd[[:space:]]*`)$/) return 1
    return 0
  }

  function check_seg(raw_seg, clean_seg,   norm, low, rlow, ntok, toks, ti, tv, has_rec) {
    if (raw_seg ~ /^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]*$/) {
      eq_pos = index(raw_seg, "=")
      vname = substr(raw_seg, 1, eq_pos - 1); gsub(/^[[:space:]]+/, "", vname)
      vval = substr(raw_seg, eq_pos + 1); gsub(/[[:space:]]+$/, "", vval)
      varmap[vname] = vval
      return ""
    }
    norm = trim_prefix(clean_seg)
    if (norm == "") return ""
    low = tolower(norm)
    rlow = tolower(trim_prefix(raw_seg))

    if (rlow ~ /^(su|bash|sh|zsh|dash|eval|ssh|cmd|powershell|pwsh)[[:space:]].*(rm[[:space:]]+-[a-z]*[rf]|git[[:space:]]+reset[[:space:]]+--hard|drop[[:space:]]+table|truncate[[:space:]]+table|mkfs)/) return "wrapped-destructive"

    if (low ~ /^(rm|rmdir|shred)([[:space:]]|$)/) {
      if (low ~ /^(rm|rmdir|shred)[[:space:]]+.*(\*|\?)/) return "wildcard-delete"
      if (rlow ~ /^(rm|rmdir|shred)[[:space:]]+.*["\047][^"\047]*(\*|\?)[^"\047]*["\047]/) return "wildcard-delete"
      has_rec = (low ~ /[[:space:]]-[a-z]*r[a-z]*([[:space:]]|$)|[[:space:]]--recursive([[:space:]]|$)/)
      if (has_rec) {
        ntok = split(trim_prefix(raw_seg), toks, /[[:space:]]+/)
        for (ti = 2; ti <= ntok; ti++) {
          tv = toks[ti]
          if (tv ~ /^\$[A-Za-z_][A-Za-z0-9_]*$/) {
            vn = substr(tv, 2)
            if (vn in varmap) tv = varmap[vn]
          }
          if (is_danger_tok(tv)) return "rm-root-or-cwd"
        }
      }
    }

    if (low ~ /^find[[:space:]]+.*([[:space:]]-delete([[:space:]]|$)|[[:space:]]-exec(dir)?[[:space:]]+([^[:space:]]*\/)?rm([[:space:]]|$))/) return "find-delete"
    if (rlow ~ /^find[[:space:]]+.*-exec(dir)?[[:space:]]+([^[:space:]]*\/)?(sh|bash)[[:space:]].*rm/) return "find-delete"
    if (low ~ /^xargs[[:space:]]+((-[^[:space:]]+[[:space:]]+)*)([^[:space:]]*\/)?rm([[:space:]]|$)/) return "xargs-rm"

    if (low ~ /^git([[:space:]]|$)/) {
      if (rlow ~ /-c[[:space:]]+alias\.[^=[:space:]]+=["\047]?!/) return "git-config-exec"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)reset[[:space:]]+(.*[[:space:]])?--hard([[:space:]]|$)/) return "git-reset-hard"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)clean[[:space:]]+(.*[[:space:]])?(-[a-z]*f|--force)([[:space:]]|$)/ && low !~ /[[:space:]](-[a-z]*n|--dry-run)([[:space:]]|$)/) return "git-clean-force"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)push[[:space:]]+(.*[[:space:]])?(--force(=true)?|--mirror|-[a-z]*f[a-z]*)([[:space:]]|$)/) return "git-push-force"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)push[[:space:]]+(.*[[:space:]])?(--delete|-d)([[:space:]]|$)/) return "git-push-delete"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)switch[[:space:]]+(.*[[:space:]])?(-f|--force|--discard-changes)([[:space:]]|$)/) return "git-switch-force"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)checkout[[:space:]]+(.*[[:space:]])?(-f|--force)([[:space:]]|$)/) return "git-checkout-force"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)checkout[[:space:]]+(.*[[:space:]])?(\.[\/\\]?|:\/|:)([[:space:]]|$)/ && low !~ /[[:space:]](-p|--patch)([[:space:]]|$)/) return "git-discard-all"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)restore[[:space:]]+(.*[[:space:]])?(\.[\/\\]?|:\/|:)([[:space:]]|$)/) {
        if ((norm !~ /[[:space:]](--staged|-S)([[:space:]]|$)/) || (norm ~ /[[:space:]](--worktree|-W)([[:space:]]|$)/)) return "git-discard-all"
      }
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)stash[[:space:]]+(clear|drop)([[:space:]]|$)/) return "git-stash-drop"
      if (norm ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)branch[[:space:]]+(.*[[:space:]])?-D([[:space:]]|$)/) return "git-branch-force-delete"
      if (low ~ /^git[[:space:]]+((-[cC][[:space:]]+[^[:space:]]+[[:space:]]+|--[a-z-]+(=[^[:space:]]+)?[[:space:]]+)*)branch[[:space:]]+(.*[[:space:]])?(-d|--delete)([[:space:]]|$)/ && low ~ /[[:space:]](-f|--force)([[:space:]]|$)/) return "git-branch-force-delete"
    }

    if (low ~ /^(terraform|tofu)[[:space:]]+(destroy([[:space:]]|$)|apply[[:space:]]+(.*[[:space:]])?--?destroy([[:space:]]|$))/) return "terraform-destroy"
    if (low ~ /^mkfs/) return "disk-format"
    if (low ~ /^dd[[:space:]]+(.*[[:space:]])?of=\/dev\// && low !~ /of=\/dev\/null([[:space:]]|$)/) return "disk-wipe"
    if (norm ~ /^chmod[[:space:]]+(.*[[:space:]])?(-[a-zA-Z]*R|--recursive)[[:space:]]+(.*[[:space:]])?\/\*?([[:space:]]|$)/) return "chmod-root"

    if (low !~ /^(echo|printf|grep|egrep|fgrep|rg|git|curl|wget|python|python3|node|pytest|cd|cat)([[:space:]]|$)/) {
      if (rlow ~ /(^|[^a-z0-9_])drop[[:space:]]+(table|database|schema)([^a-z0-9_]|$)/) return "sql-drop"
      if (rlow ~ /(^|[^a-z0-9_])truncate[[:space:]]+(table[[:space:]]+)?[a-z_"`\[]/) return "sql-truncate"
    }
    return ""
  }

  function process_logical_line(line,   cl, raw_tmp, cl_tmp, n_cl, n_raw, k, rseg, reason) {
    if (line ~ /^[[:space:]]*$/) return ""
    cl = strip_quotes(line)
    # Cross-pipe checks
    if (tolower(cl) ~ /base64[[:space:]]+(-d|--decode)[[:space:]]*\|[[:space:]]*(sh|bash|zsh|dash)([[:space:]]|$)/) return "encoded-shell-pipe"
    if (tolower(cl) ~ /\|[[:space:]]*(psql|mysql|mariadb|sqlite3|sqlcmd)([[:space:]]|$)/) {
      if (tolower(line) ~ /(drop[[:space:]]+(table|database|schema)|truncate[[:space:]]+(table[[:space:]]+)?[a-z_"`\[])/) return "sql-stdin-pipe"
      if (tolower(cl) ~ /cat[[:space:]].*\.sql[[:space:]]*\|/) return "sql-stdin-pipe"
    }
    raw_tmp = line; cl_tmp = cl
    gsub(/&&|\|\||[;|]/, "\037", cl_tmp)
    gsub(/&&|\|\||[;|]/, "\037", raw_tmp)
    n_cl = split(cl_tmp, cl_segs, "\037")
    n_raw = split(raw_tmp, raw_segs, "\037")
    for (k = 1; k <= n_cl; k++) {
      rseg = (k <= n_raw ? raw_segs[k] : "")
      reason = check_seg(rseg, cl_segs[k])
      if (reason != "") return reason
    }
    return ""
  }

  BEGIN { in_hd = 0; hd_tag = ""; hd_sql = 0; hd_sh = 0; q_sq = 0; q_dq = 0; q_buf = "" }
  {
    sub(/\r$/, "")
    # Heredoc body handling
    if (in_hd) {
      t = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", t)
      if (t == hd_tag) { in_hd = 0; hd_tag = ""; hd_sql = 0; hd_sh = 0; next }
      if (hd_sql && tolower($0) ~ /(drop[[:space:]]+(table|database|schema)|truncate[[:space:]]+(table[[:space:]]+)?[a-z_"`\[])/) {
        print "sql-heredoc"; exit 0
      }
      if (hd_sh) {
        r = process_logical_line($0)
        if (r != "") { print r; exit 0 }
      }
      next
    }
    # Detect heredoc header when not inside multi-line quote
    if (!q_sq && !q_dq && match($0, /<<-?[[:space:]]*["\047]?[A-Za-z_][A-Za-z0-9_]*["\047]?/)) {
      seg = substr($0, RSTART, RLENGTH)
      sub(/^<<-?[[:space:]]*/, "", seg)
      gsub(/["\047]/, "", seg)
      hd_tag = seg; in_hd = 1
      hd_sql = (tolower($0) ~ /(^|[[:space:];&|])(psql|mysql|mariadb|sqlite3|sqlcmd)([[:space:]]|$)/)
      hd_sh = (tolower($0) ~ /(^|[[:space:];&|])(sh|bash|zsh|dash)([[:space:]]|$)/)
      r = process_logical_line($0)
      if (r != "") { print r; exit 0 }
      next
    }
    # Track multi-line quotes so `git commit -m "...\nrm -rf *\n..."` stays one logical line
    n = length($0)
    for (i = 1; i <= n; i++) {
      c = substr($0, i, 1)
      if (q_dq && c == "\\" && i < n) { i++; continue }
      if (c == "\047" && !q_dq) q_sq = !q_sq
      else if (c == "\"" && !q_sq) q_dq = !q_dq
    }
    if (q_sq || q_dq) {
      q_buf = q_buf $0 " "
      next
    }
    full_line = (q_buf != "" ? q_buf $0 : $0)
    q_buf = ""
    r = process_logical_line(full_line)
    if (r != "") { print r; exit 0 }
  }
  END {
    if (q_buf != "") {
      r = process_logical_line(q_buf)
      if (r != "") print r
    }
  }
')"

if [[ -n "$REASON" ]]; then
  {
    echo "BLOCKED BY GUARDRAIL: Destructive or wildcard command blocked ($REASON)"
    echo "Command: ${CMD:0:300}"
    echo "Safe alternative: Move unwanted files to _trash_box/ using exact paths, or recover via git stash / git revert."
  } >&2
  exit 2
fi

exit 0
