<#
.SYNOPSIS
Windows PowerShell PreToolUse Hook - Destructive Command Speed Bump
.DESCRIPTION
Delegates to the sibling zero-dependency Python lexer engine (block-dangerous.py)
when a working Python runtime is available (passing both stdin and -TestCommand via
UTF-8 JSON stdin to avoid PowerShell 5.1 quote splitting). Automatically falls back
to a hardened PowerShell regex checker when Python is absent OR exits with an
unexpected error code (never failing open on broken Python/Store stubs).
Exits with code 2 on block; code 0 on allow.
Self-test:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\block-dangerous.ps1 -TestCommand "rm -rf *.py"
#>
param(
  [string]$TestCommand = ""
)

$ErrorActionPreference = 'Stop'

function Read-StdinUtf8 {
  $utf8 = New-Object System.Text.UTF8Encoding($false)
  $reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
  $text = $reader.ReadToEnd()
  if ($null -eq $text) { return "" }
  return $text.TrimStart([char]0xFEFF)
}

$rawStdinCache = $null
if ([string]::IsNullOrEmpty($TestCommand)) {
  $rawStdinCache = Read-StdinUtf8
}

# Fast path: delegate to sibling block-dangerous.py when a working Python is available.
# Always pass payload via UTF-8 stdin JSON (immune to PS 5.1 argument quote-splitting).
# If Python is missing or broken (rc not in {0, 2}, e.g. 49/9009/1), fall through to PS fallback.
$pyEngine = Join-Path $PSScriptRoot "block-dangerous.py"
if (($env:GUARDRAIL_DISABLE_PYTHON -ne '1') -and (Test-Path -LiteralPath $pyEngine)) {
  $payloadToSend = $rawStdinCache
  if (-not [string]::IsNullOrEmpty($TestCommand)) {
    $payloadToSend = (@{ tool_name = "Bash"; tool_input = @{ command = $TestCommand } } | ConvertTo-Json -Compress)
  }
  foreach ($cand in @('python', 'python3', 'py')) {
    $found = Get-Command $cand -ErrorAction SilentlyContinue
    if ($null -eq $found) { continue }
    $pyBin = $found.Source
    try {
      $psi = New-Object System.Diagnostics.ProcessStartInfo
      $psi.FileName = $pyBin
      $psi.Arguments = "-B `"$pyEngine`" --dialect ps"
      $psi.UseShellExecute = $false
      $psi.RedirectStandardInput = $true
      $psi.RedirectStandardOutput = $true
      $psi.RedirectStandardError = $true
      $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
      $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
      $proc = [System.Diagnostics.Process]::Start($psi)
      $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
      $writer = New-Object System.IO.StreamWriter($proc.StandardInput.BaseStream, $utf8NoBom)
      $writer.Write($payloadToSend)
      $writer.Close()
      $stdout = $proc.StandardOutput.ReadToEnd()
      $stderr = $proc.StandardError.ReadToEnd()
      $proc.WaitForExit()
      if ($proc.ExitCode -eq 0) {
        if ($stdout) { [Console]::Out.Write($stdout) }
        exit 0
      }
      if (($proc.ExitCode -eq 2) -and ($stderr -match 'BLOCKED BY GUARDRAIL')) {
        if ($stdout) { [Console]::Out.Write($stdout) }
        if ($stderr) { [Console]::Error.Write($stderr) }
        exit 2
      }
      # Non-0/non-2 exit (e.g. broken Python, Windows Store alias rc=49/9009): try next candidate or fallback
    } catch {
      continue
    }
  }
}

# Fallback path (pure PowerShell when Python is absent or broken)
$cmd = $TestCommand
if ([string]::IsNullOrEmpty($cmd)) {
  $raw = $rawStdinCache
  if (-not [string]::IsNullOrWhiteSpace($raw)) {
    try {
      $obj = $raw | ConvertFrom-Json
      if ($null -ne $obj.tool_input -and $null -ne $obj.tool_input.command) {
        $cmd = [string]$obj.tool_input.command
      } elseif ($null -ne $obj.command) {
        $cmd = [string]$obj.command
      }
    } catch {
      if ($raw.TrimStart().StartsWith('{')) {
        if ($raw -match '"command"\s*:\s*"((?:\\.|[^"\\])*)') {
          $cmd = $Matches[1] -replace '\\"', '"' -replace '\\n', "`n"
        }
      } else {
        $cmd = $raw
      }
    }
  }
}

if ([string]::IsNullOrWhiteSpace($cmd)) { exit 0 }

function Block-Now {
  param([string]$Reason, [string]$OriginalCmd)
  $preview = if ($OriginalCmd.Length -gt 300) { $OriginalCmd.Substring(0, 300) + "... (truncated)" } else { $OriginalCmd }
  [Console]::Error.WriteLine("BLOCKED BY GUARDRAIL: Destructive or wildcard command blocked ($Reason)")
  [Console]::Error.WriteLine("Command: $preview")
  [Console]::Error.WriteLine("Safe alternative: Move unwanted files to _trash_box/ via exact paths, or use git stash / git revert.")
  exit 2
}

# Strip heredoc bodies for non-SQL/non-shell commands; inspect SQL/shell heredocs directly
function Preprocess-HeredocsAndMultiline {
  param([string]$Text)
  $lines = $Text -split "\r?\n"
  $out = New-Object System.Collections.Generic.List[string]
  $i = 0
  while ($i -lt $lines.Count) {
    $ln = $lines[$i]
    if ($ln -match '<<-?\s*([''"]?)([A-Za-z_][A-Za-z0-9_]*)\1') {
      $delim = $Matches[2]
      $isSqlHdr = $ln -match '(?i)\b(psql|mysql|mariadb|sqlite3|sqlcmd)\b'
      $isShHdr = $ln -match '(?i)\b(sh|bash|zsh|dash|pwsh|powershell)\b'
      $out.Add($ln)
      $i++
      $bodyLines = New-Object System.Collections.Generic.List[string]
      while ($i -lt $lines.Count) {
        $cur = $lines[$i]
        $i++
        if ($cur.Trim() -eq $delim) { break }
        $bodyLines.Add($cur)
      }
      $body = ($bodyLines -join "`n")
      if ($isSqlHdr -and ($body -match '(?i)\b(DROP\s+(TABLE|DATABASE|SCHEMA)|TRUNCATE\s+(TABLE\s+)?[A-Za-z_"`\[])')) {
        Block-Now 'sql-heredoc' $Text
      }
      if ($isShHdr) {
        foreach ($bl in $bodyLines) { $out.Add($bl) }
      }
      continue
    }
    $out.Add($ln)
    $i++
  }

  # Collapse multi-line single/double quotes (PS-aware: backslash does NOT escape " inside double quotes)
  $collapsed = New-Object System.Collections.Generic.List[string]
  $inSq = $false
  $inDq = $false
  $buf = ""
  foreach ($ln in $out) {
    $len = $ln.Length
    for ($k = 0; $k -lt $len; $k++) {
      $ch = $ln[$k]
      if ($inSq) {
        if ($ch -eq "'" -and ($k + 1) -lt $len -and $ln[$k + 1] -eq "'") { $k++; continue }
        if ($ch -eq "'") { $inSq = $false }
      } elseif ($inDq) {
        if ($ch -eq '`' -and ($k + 1) -lt $len) { $k++; continue }
        if ($ch -eq '"') { $inDq = $false }
      } else {
        if ($ch -eq "'") { $inSq = $true }
        elseif ($ch -eq '"') { $inDq = $true }
      }
    }
    if ($inSq -or $inDq) {
      $buf += $ln + " "
    } else {
      if ($buf.Length -gt 0) { $collapsed.Add($buf + $ln); $buf = "" }
      else { $collapsed.Add($ln) }
    }
  }
  if ($buf.Length -gt 0) { $collapsed.Add($buf) }
  return $collapsed
}

function Strip-QuotedStringsPs {
  param([string]$Text)
  # PS-safe quote stripper: inside double quotes, only backtick escapes (never backslash), so "C:\" closes cleanly
  $sb = New-Object System.Text.StringBuilder
  $inSq = $false; $inDq = $false; $len = $Text.Length
  for ($i = 0; $i -lt $len; $i++) {
    $ch = $Text[$i]
    if ($inSq) {
      if ($ch -eq "'") { $inSq = $false; [void]$sb.Append("'") }
    } elseif ($inDq) {
      if ($ch -eq '`' -and ($i + 1) -lt $len) { $i++; continue }
      if ($ch -eq '"') { $inDq = $false; [void]$sb.Append('"') }
    } else {
      if ($ch -eq "'") { $inSq = $true; [void]$sb.Append("'") }
      elseif ($ch -eq '"') { $inDq = $true; [void]$sb.Append('"') }
      elseif ($ch -eq '#' -and ($i -eq 0 -or [char]::IsWhiteSpace($Text[$i - 1]))) { break }
      else { [void]$sb.Append($ch) }
    }
  }
  return $sb.ToString()
}

function Strip-CommandPrefix {
  param([string]$Seg)
  $s = $Seg.Trim()
  while ($s -match '^(?:&\s+|[A-Za-z_][A-Za-z0-9_]*=\S+\s+|(?:sudo|doas|env|command|time|nohup|nice|setsid|stdbuf|busybox|wsl)\b(?:\s+-[A-Za-z0-9-]+(?:\s+\S+)?)*\s+|timeout\s+(?:-\S+\s+)*\S+\s+|(?:if|then|elif|else|do)\s+)') {
    $s = [regex]::Replace($s, '^(?:&\s+|[A-Za-z_][A-Za-z0-9_]*=\S+\s+|(?:sudo|doas|env|command|time|nohup|nice|setsid|stdbuf|busybox|wsl)\b(?:\s+-[A-Za-z0-9-]+(?:\s+\S+)?)*\s+|timeout\s+(?:-\S+\s+)*\S+\s+|(?:if|then|elif|else|do)\s+)', '').TrimStart()
  }
  return $s
}

function Test-DangerousTargetToken {
  param([string]$Tok)
  $t = $Tok.Trim()
  if ($t -match '^@?\((.*)\)$') { $t = $Matches[1].Trim() }
  if ($t.Length -ge 2 -and (($t.StartsWith("'") -and $t.EndsWith("'")) -or ($t.StartsWith('"') -and $t.EndsWith('"')))) {
    $t = $t.Substring(1, $t.Length - 2)
  }
  if ($t -match "^\$'([^']*)'$") { $t = $Matches[1] }
  if ([string]::IsNullOrWhiteSpace($t)) { return $false }
  $low = $t.ToLowerInvariant()
  if ($low -match '^(?:[a-z]:[\\/]*|[\\/]+|\.[\\/]*(?:\.\.?[\\/]*)*|\.\.[\\/]*(?:\.\.?[\\/]*)*|~[a-z0-9_.-]*(?:[\\/]+(?:\.\.?[\\/]*)*)?|\$\{?(?:home|pwd)\}?[\\/]*(?:\.\.?[\\/]*)*|\$\(\s*pwd\s*\)|`\s*pwd\s*`|\$env:(?:userprofile|systemdrive|home)[\\/]*|%(?:userprofile|systemdrive)%[\\/]*)$') {
    return $true
  }
  return $false
}

function Strip-TrailingCommentPs {
  param([string]$Text)
  $inSq = $false; $inDq = $false; $len = $Text.Length
  for ($i = 0; $i -lt $len; $i++) {
    $ch = $Text[$i]
    if ($inSq) {
      if ($ch -eq "'") { $inSq = $false }
    } elseif ($inDq) {
      if ($ch -eq '`' -and ($i + 1) -lt $len) { $i++; continue }
      if ($ch -eq '"') { $inDq = $false }
    } else {
      if ($ch -eq "'") { $inSq = $true }
      elseif ($ch -eq '"') { $inDq = $true }
      elseif ($ch -eq '#' -and ($i -eq 0 -or [char]::IsWhiteSpace($Text[$i - 1]))) {
        return $Text.Substring(0, $i).TrimEnd()
      }
    }
  }
  return $Text
}

$processedLines = Preprocess-HeredocsAndMultiline $cmd
$varMap = @{}

foreach ($rawLine in $processedLines) {
  if ([string]::IsNullOrWhiteSpace($rawLine)) { continue }
  $rawLineNoComment = Strip-TrailingCommentPs $rawLine
  $cleanLine = Strip-QuotedStringsPs $rawLineNoComment

  # Pipeline checks across whole line
  if ($cleanLine -match '(?i)\|\s*(Remove-Item|ri|del|erase)\b' -and $cleanLine -notmatch '(?i)-WhatIf\b') {
    Block-Now 'pipeline-remove-item' $cmd
  }
  if ($cleanLine -match '(?i)\|\s*(ForEach-Object|foreach|%)\s*\{[^}]*\b(Remove-Item|ri|del|erase|rm)\b') {
    Block-Now 'pipeline-remove-item' $cmd
  }
  if ($cleanLine -match '(?i)base64\s+(-d|-D|--decode)\s*\|\s*(sh|bash|zsh|dash)\b') {
    Block-Now 'encoded-shell-pipe' $cmd
  }
  if ($rawLine -match '(?i)\b(DROP\s+(TABLE|DATABASE|SCHEMA)|TRUNCATE\s+(TABLE\s+)?[A-Za-z_"`\[])' -and $cleanLine -match '(?i)\|\s*(psql|mysql|mariadb|sqlite3|sqlcmd)\b') {
    Block-Now 'sql-stdin-pipe' $cmd
  }
  if ($cleanLine -match '(?i)\bcat\b.*\.sql\b.*\|\s*(psql|mysql|mariadb|sqlite3|sqlcmd)\b') {
    Block-Now 'sql-stdin-pipe' $cmd
  }

  $rawSegments = [regex]::Split($rawLineNoComment, '\s*(?:&&|\|\||[;|])\s*')
  $cleanSegments = [regex]::Split($cleanLine, '\s*(?:&&|\|\||[;|])\s*')

  for ($idx = 0; $idx -lt $cleanSegments.Count; $idx++) {
    $rawSegOrig = if ($idx -lt $rawSegments.Count) { $rawSegments[$idx].Trim() } else { "" }
    # Track simple var assignment: d=. or $d = 'C:\'
    if ($rawSegOrig -match '^\$?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$') {
      $varMap[$Matches[1]] = $Matches[2].Trim()
      continue
    }

    $norm = Strip-CommandPrefix $cleanSegments[$idx]
    if ([string]::IsNullOrWhiteSpace($norm)) { continue }
    $rawSeg = Strip-CommandPrefix $rawSegOrig

    # EncodedCommand / iex / nested scriptblocks / shell -c
    if ($rawSeg -match '(?i)^(powershell|pwsh)\b.*\s-(e|ec|en|enc|enco|encod|encode|encoded|encodedc|encodedco|encodedcom|encodedcomm|encodedcomma|encodedcomman|encodedcommand)\s+\S+') {
      Block-Now 'powershell-encoded-command' $cmd
    }
    if ($rawSeg -match '(?i)(?:^|\s)(su|bash|sh|zsh|powershell|pwsh|cmd|eval|iex|invoke-expression|ssh)\b.*\b(rm\s+-[a-z]*[rf]|Remove-Item|git\s+reset\s+--hard|DROP\s+TABLE|TRUNCATE\s+TABLE|mkfs)\b') {
      Block-Now 'wrapped-destructive' $cmd
    }
    if ($rawSeg -match '(?i)\{\s*[^}]*\b(Remove-Item|ri|del|erase|rm)\b[^}]*\}') {
      Block-Now 'scriptblock-delete' $cmd
    }

    # Delete commands (respect -WhatIf per segment!)
    if ($norm -match '(?i)^(Remove-Item|ri|del|erase|rd|rmdir|rm|shred)\b') {
      if ($norm -match '(?i)\s-(whatif|wi)(\s|$)') { continue }
      $isLiteral = $norm -match '(?i)\s-(literalpath|lp)(\s|$)'
      $hasRec = $norm -match '(?i)(\s-[a-z]*r[a-z]*(\s|$)|\s--recursive(\s|$)|\s-r(?:e(?:c(?:u(?:r(?:se?)?)?)?)?)?(\s|$)|\s/s(\s|$))'
      $toks = [regex]::Matches($rawSeg, '@?\([^)]*\)|''[^'']*''|"[^"]*"|\S+') | ForEach-Object { $_.Value }
      for ($ti = 1; $ti -lt $toks.Count; $ti++) {
        $tv = $toks[$ti]
        if ($tv -match '^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$' -and $varMap.ContainsKey($Matches[1])) {
          $tv = $varMap[$Matches[1]]
        }
        if (-not $isLiteral -and $tv -match '(\*|\?)') {
          Block-Now 'wildcard-delete' $cmd
        }
        if ($hasRec -and (Test-DangerousTargetToken $tv)) {
          Block-Now 'recurse-root' $cmd
        }
      }
    }

    if ($norm -match '(?i)^find\b.*(\s-delete(\s|$)|\s-exec(?:dir)?\s+(?:[^\s]*[\\/])?(rm|rmdir|Remove-Item|sh|bash)\b)') {
      if ($rawSeg -match '(?i)(-delete|-exec(?:dir)?\s+(?:[^\s]*[\\/])?(rm|rmdir|Remove-Item)\b|-exec(?:dir)?\s+(?:[^\s]*[\\/])?(sh|bash)\b.*\brm\b)') {
        Block-Now 'find-delete' $cmd
      }
    }
    if ($norm -match '(?i)^xargs\b(?:\s+-[^\s]+|\s+-[IlnPdE]\s+\S+)*\s+(?:[^\s]*[\\/])?(rm|rmdir|Remove-Item)\b') {
      Block-Now 'xargs-rm' $cmd
    }

    # Git destructive commands (with false-positive guards per segment)
    if ($norm -match '(?i)^git\b') {
      if ($rawSeg -match '(?i)-c\s+alias\.[^=\s]+=[''"]?!') { Block-Now 'git-config-exec' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+reset\b.*\s--hard(\s|$)') { Block-Now 'git-reset-hard' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+clean\b.*(\s-[a-z]*f|\s--force(\s|$))' -and $norm -notmatch '(?i)\s(-[a-z]*n|--dry-run)(\s|$)') { Block-Now 'git-clean-force' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+push\b.*(\s--force(?:=true)?(\s|$)|\s--mirror(\s|$)|\s-[a-z]*f[a-z]*(\s|$))') { Block-Now 'git-push-force' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+push\b.*(\s--delete(\s|$)|\s-d(\s|$))') { Block-Now 'git-push-delete' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+switch\b.*(\s-f(\s|$)|\s--force(\s|$)|\s--discard-changes(\s|$))') { Block-Now 'git-switch-force' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+checkout\b.*(\s-f(\s|$)|\s--force(\s|$))') { Block-Now 'git-checkout-force' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+checkout\b.*\s+(\.[\\/]?|:/|:)(\s|$)' -and $norm -notmatch '(?i)\s(-p|--patch)(\s|$)') { Block-Now 'git-discard-all' $cmd }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+restore\b.*\s+(\.[\\/]?|:/|:)(\s|$)') {
        $isStaged = $norm -match '(?i)\s(--staged|-S)(\s|$)'
        $isWorktree = $norm -match '(?i)\s(--worktree|-W)(\s|$)'
        if (-not $isStaged -or $isWorktree) { Block-Now 'git-discard-all' $cmd }
      }
      if ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+stash\s+(clear|drop)\b') { Block-Now 'git-stash-drop' $cmd }
      if ($norm -match '^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+branch\b.*\s-D(\s|$)' -or
          ($norm -match '(?i)^git\b(?:\s+-[Cc]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*\s+branch\b.*(\s-d|\s--delete)(\s|$)' -and $norm -match '(?i)(\s-f|\s--force)(\s|$)')) {
        Block-Now 'git-branch-force-delete' $cmd
      }
    }

    if ($norm -match '(?i)^(?:terraform|tofu)\s+(?:destroy\b|apply\b.*\s--?destroy\b)') { Block-Now 'terraform-destroy' $cmd }
    if ($norm -match '(?i)^mkfs') { Block-Now 'disk-format' $cmd }
    if ($norm -match '(?i)^dd\b.*\bof=/dev/' -and $norm -notmatch '(?i)\bof=/dev/null(\s|$)') { Block-Now 'disk-wipe' $cmd }
    if ($norm -match '^chmod\b.*(\s-[a-zA-Z]*R|\s--recursive)\b.*\s+/\*?(\s|$)') { Block-Now 'chmod-root' $cmd }

    if ($norm -notmatch '(?i)^(echo|write-output|write-host|printf|grep|rg|select-string|git|curl|invoke-webrequest|python|python3|node|pytest|cd|cat)\b') {
      if ($rawSeg -match '(?i)\bDROP\s+(TABLE|DATABASE|SCHEMA)\b') { Block-Now 'sql-drop' $cmd }
      if ($rawSeg -match '(?i)\bTRUNCATE\s+(TABLE\s+)?[A-Za-z_"`\[]') { Block-Now 'sql-truncate' $cmd }
    }
  }
}

exit 0
