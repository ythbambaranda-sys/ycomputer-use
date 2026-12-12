<#
.SYNOPSIS
  Sets up Ycomputer use in Claude Code, Antigravity, Codex and Gemini CLI.

.DESCRIPTION
  Without a switch it sets up every one of these apps it finds on this PC:

  Claude Code   an agent: type @ in a new session and pick "Ycomputer use". The tool only runs where you pick it.
  Antigravity   the tool, and a plugin that comes up when you type @ and the first letters of its name
  Codex         the tool
  Gemini CLI    the tool; its entry comes up when you type @

.EXAMPLE
  .\scripts\install.ps1
  .\scripts\install.ps1 -ClaudeCode -Antigravity

.NOTES
  A file that is already there is copied to *.bak before it is changed.
#>
param(
    [switch]$ClaudeCode,
    [switch]$Antigravity,
    [switch]$Codex,
    [switch]$Gemini
)
$ErrorActionPreference = "Continue"  # native CLIs write to stderr; don't let PowerShell 5.1 turn that into errors
$name = "ycomputer-use"
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root ".venv\Scripts\$name.exe"
$asked = $ClaudeCode -or $Antigravity -or $Codex -or $Gemini

if (-not (Test-Path -LiteralPath $exe)) {
    Write-Host "Installing dependencies (uv sync)..."
    uv sync --project $root
    if (-not (Test-Path -LiteralPath $exe)) { throw "Could not find $exe after 'uv sync'." }
}

function Save-Text([string]$Path, [string]$Text) {
    $dir = Split-Path $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force $dir -ErrorAction Stop | Out-Null }
    if (Test-Path -LiteralPath $Path) { Copy-Item -LiteralPath $Path "$Path.bak" -Force -ErrorAction Stop }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding $false))
}

function Add-Server([string]$Path, $Entry) {
    # .NET reads these files as UTF-8; Get-Content in Windows PowerShell would garble accented letters.
    $raw = if (Test-Path -LiteralPath $Path) { [System.IO.File]::ReadAllText($Path) } else { "" }
    $json = if ($raw.Trim()) { $raw | ConvertFrom-Json -ErrorAction Stop } else { [pscustomobject]@{} }
    if (-not $json.PSObject.Properties["mcpServers"]) {
        $json | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
    }
    $json.mcpServers | Add-Member -NotePropertyName $name -NotePropertyValue $Entry -Force
    Save-Text $Path ($json | ConvertTo-Json -Depth 32)
}

function Show-ByHand([string]$Path, $Problem) {
    Write-Host "Could not change $Path ($($Problem.Exception.Message)). Add this to its mcpServers yourself:"
    Write-Host ('  "' + $name + '": { "command": "' + ($exe -replace '\\', '\\') + '" }')
}

# ---------------------------------------------------------------- Claude Code
$claudeHome = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE ".claude" }
if ($ClaudeCode -or (-not $asked -and (Test-Path -LiteralPath $claudeHome))) {
    $agent = [System.IO.File]::ReadAllText((Join-Path $root "apps\claude\$name.md"))
    Save-Text (Join-Path $claudeHome "agents\$name.md") $agent.Replace("{{COMMAND}}", $exe.Replace("'", "''"))
    Write-Host "Claude Code: start a new session, type @ and pick 'Ycomputer use'."
} elseif (-not $asked) { Write-Host "Claude Code: not found, skipped." }

# ---------------------------------------------------------------- Antigravity
$agHome = Join-Path $env:USERPROFILE ".gemini\config"
if ($Antigravity -or (-not $asked -and (Test-Path -LiteralPath $agHome))) {
    $cfg = Join-Path $agHome "mcp_config.json"
    try { Add-Server $cfg ([pscustomobject]@{ command = $exe; args = @() }) } catch { Show-ByHand $cfg $_ }
    $plugins = Join-Path $agHome "plugins"
    New-Item -ItemType Directory -Force $plugins | Out-Null
    Copy-Item -LiteralPath (Join-Path $root "apps\antigravity\$name") $plugins -Recurse -Force
    Write-Host "Antigravity: close it completely and open it again, then type @ycom in a message."
} elseif (-not $asked) { Write-Host "Antigravity: not found, skipped." }

# ---------------------------------------------------------------- Codex
if ($Codex -or (-not $asked -and (Get-Command codex -ErrorAction SilentlyContinue))) {
    if (Get-Command codex -ErrorAction SilentlyContinue) {
        $codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
        $cfg = Join-Path $codexHome "config.toml"
        if (Test-Path -LiteralPath $cfg) { Copy-Item -LiteralPath $cfg "$cfg.bak" -Force }
        try { codex mcp remove $name *> $null } catch { }
        codex mcp add $name -- $exe
        if (Test-Path -LiteralPath $cfg) {
            $lines = [System.Collections.Generic.List[string]][System.IO.File]::ReadAllLines($cfg)
            $header = $lines.FindIndex({ param($l) $l.Trim() -in @("[mcp_servers.$name]", "[mcp_servers.`"$name`"]") })
            if ($header -ge 0) {
                $end = $lines.Count
                for ($i = $header + 1; $i -lt $lines.Count; $i++) { if ($lines[$i].TrimStart().StartsWith("[")) { $end = $i; break } }
                $has = $false
                for ($i = $header + 1; $i -lt $end; $i++) { if ($lines[$i] -match '^\s*tool_timeout_sec\s*=') { $has = $true } }
                if (-not $has) {
                    $lines.Insert($header + 1, "tool_timeout_sec = 600")  # so long waits don't time out
                    [System.IO.File]::WriteAllText($cfg, (($lines -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding $false))
                }
            }
        }
        Write-Host "Codex: added. Start a new session and ask for Ycomputer use."
    } else {
        Write-Host "Codex CLI not found. Run later:  codex mcp add $name -- `"$exe`""
    }
} elseif (-not $asked) { Write-Host "Codex: not found, skipped." }

# ---------------------------------------------------------------- Gemini CLI
if ($Gemini -or (-not $asked -and (Get-Command gemini -ErrorAction SilentlyContinue))) {
    $cfg = Join-Path $env:USERPROFILE ".gemini\settings.json"
    try {
        Add-Server $cfg ([pscustomobject]@{ command = $exe; timeout = 600000 })
        Write-Host "Gemini CLI: start it again, then type @ycom in a message."
    } catch { Show-ByHand $cfg $_ }
} elseif (-not $asked) { Write-Host "Gemini CLI: not found, skipped." }

Write-Host ""
Write-Host "Open the AI app on the virtual desktop you want it to control. Ctrl+Alt+Esc pauses the AI at any time."
