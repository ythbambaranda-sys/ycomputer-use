<#
.SYNOPSIS
  Sets up Ycomputer use in Claude Code, Antigravity, Codex and Gemini CLI.

.DESCRIPTION
  Without a switch it sets up every one of these apps it finds on this PC:

  Claude Code   an agent: type @ in a new session and pick "Ycomputer use". The tool only runs where you pick it.
  Antigravity   the tool, and a plugin that comes up when you type @ and the first letters of its name
  Codex         a plugin: type @ in a new chat in the ChatGPT app and pick "Ycomputer use"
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
$build = Join-Path $root "target\release\$name.exe"
$asked = $ClaudeCode -or $Antigravity -or $Codex -or $Gemini

Write-Host "Building the Rust MCP server..."
cargo build --release --locked --manifest-path (Join-Path $root "Cargo.toml") --target-dir (Join-Path $root "target")
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $build)) { throw "Rust build failed. Check cargo and the MSVC build tools." }

# Running clients lock their executable on Windows. Give each build its own
# location so updates and cargo clean never disrupt active clients.
$hash = (Get-FileHash -LiteralPath $build -Algorithm SHA256 -ErrorAction Stop).Hash
$binDir = Join-Path $env:LOCALAPPDATA "$name\bin\$($hash.Substring(0,16))"
New-Item -ItemType Directory -Path $binDir -Force -ErrorAction Stop | Out-Null
$exe = Join-Path $binDir "$name.exe"
if (-not (Test-Path -LiteralPath $exe)) {
    Copy-Item -LiteralPath $build -Destination $exe -ErrorAction Stop
}
if ((Get-FileHash -LiteralPath $exe -Algorithm SHA256 -ErrorAction Stop).Hash -ne $hash) {
    throw "Installed executable failed verification: $exe"
}
Write-Host "Installed $exe"

function Write-Text([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding $false))
}

function Save-Text([string]$Path, [string]$Text) {
    $dir = Split-Path $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force $dir -ErrorAction Stop | Out-Null }
    if (Test-Path -LiteralPath $Path) { Copy-Item -LiteralPath $Path "$Path.bak" -Force -ErrorAction Stop }
    Write-Text $Path $Text
}

function Read-Json([string]$Path) {
    # .NET reads these files as UTF-8; Get-Content in Windows PowerShell would garble accented letters.
    $raw = if (Test-Path -LiteralPath $Path) { [System.IO.File]::ReadAllText($Path) } else { "" }
    if ($raw.Trim()) { $raw | ConvertFrom-Json -ErrorAction Stop } else { [pscustomobject]@{} }
}

function Add-Server([string]$Path, $Entry) {
    $json = Read-Json $Path
    if (-not $json.PSObject.Properties["mcpServers"]) {
        $json | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
    }
    $json.mcpServers | Add-Member -NotePropertyName $name -NotePropertyValue $Entry -Force
    Save-Text $Path ($json | ConvertTo-Json -Depth 32)
}

function Add-Plugin([string]$Path) {
    # Puts the plugin on your personal Codex list, next to what is on it, and returns the name of that list.
    $json = Read-Json $Path
    if (-not $json.PSObject.Properties["name"]) {
        $json | Add-Member -NotePropertyName name -NotePropertyValue "personal"
        $json | Add-Member -NotePropertyName interface -NotePropertyValue ([pscustomobject]@{ displayName = "Personal" }) -Force
    }
    $entry = [pscustomobject]@{
        name     = $name
        source   = [pscustomobject]@{ source = "local"; path = "./.codex/plugins/$name" }
        policy   = [pscustomobject]@{ installation = "AVAILABLE"; authentication = "ON_INSTALL" }
        category = "Productivity"
    }
    $others = @($json.plugins | Where-Object { $_ -and $_.name -ne $name })
    $json | Add-Member -NotePropertyName plugins -NotePropertyValue @($others + $entry) -Force
    Save-Text $Path ($json | ConvertTo-Json -Depth 32)
    $json.name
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

# ---------------------------------------------------------------- Codex, also in the ChatGPT app
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
if ($Codex -or (-not $asked -and (Test-Path -LiteralPath $codexHome))) {
    $base = if ($env:HOME) { $env:HOME } else { $env:USERPROFILE }  # where Codex looks for your plugin list
    $plugins = Join-Path $base ".codex\plugins"
    New-Item -ItemType Directory -Force $plugins | Out-Null
    Copy-Item -LiteralPath (Join-Path $root "apps\codex\$name") $plugins -Recurse -Force
    $servers = Join-Path $plugins "$name\.mcp.json"
    Write-Text $servers ([System.IO.File]::ReadAllText($servers).Replace("{{COMMAND}}", $exe.Replace("\", "\\")))

    $list = Join-Path $base ".agents\plugins\marketplace.json"
    $market = ""
    try { $market = Add-Plugin $list } catch {
        Write-Host "Could not change $list ($($_.Exception.Message)). Add the plugin there yourself, as the README shows."
    }
    $installed = $false
    if ($market -and (Get-Command codex -ErrorAction SilentlyContinue)) {
        $cfg = Join-Path $codexHome "config.toml"
        if (Test-Path -LiteralPath $cfg) { Copy-Item -LiteralPath $cfg "$cfg.bak" -Force }
        codex plugin add "$name@$market" | Out-Null
        $installed = $LASTEXITCODE -eq 0
    }
    if ($installed) {
        Write-Host "Codex: close the ChatGPT app completely and open it again, then type @ in a new chat and pick 'Ycomputer use'."
    } elseif ($market) {
        Write-Host "Codex: close the ChatGPT app completely and open it again. Under Plugins, look for your personal plugins and"
        Write-Host "  press + at 'Ycomputer use'. Then type @ in a new chat and pick it."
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
