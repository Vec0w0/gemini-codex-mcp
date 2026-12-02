param(
    [string]$CodexExe
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    python -m venv (Join-Path $PSScriptRoot '.venv')
    if ($LASTEXITCODE) { throw 'Could not create the Python environment.' }
}
& $python -c "import sys, importlib.util as u, importlib.metadata as m; sys.exit(0 if u.find_spec('mcp') and m.version('mcp') == '1.30.0' else 1)"
if ($LASTEXITCODE) {
    & $python -m pip install 'mcp==1.30.0'
    if ($LASTEXITCODE) { throw 'Could not install the MCP SDK.' }
}
if (-not $CodexExe) {
    $desktop = Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($desktop) { $CodexExe = $desktop.Source }
    elseif (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue) {
        $package = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
        if ($package) { $CodexExe = Join-Path $package.InstallLocation 'app\resources\codex.exe' }
    }
}
if (-not $CodexExe -or -not (Test-Path -LiteralPath $CodexExe -PathType Leaf)) {
    throw 'Pass the absolute path to the native Codex CLI with -CodexExe.'
}
$envConfig = [ordered]@{ CODEX_WORKER_CLI = (Resolve-Path -LiteralPath $CodexExe).Path }
# Antigravity launched from the Start menu may not inherit a terminal's local proxy.
foreach ($key in 'HTTPS_PROXY','HTTP_PROXY','ALL_PROXY') {
    $value = [Environment]::GetEnvironmentVariable($key)
    $uri = $null
    if ([Uri]::TryCreate($value, [UriKind]::Absolute, [ref]$uri) -and $uri.IsLoopback -and
        -not $uri.UserInfo -and $uri.Port -gt 0 -and $uri.Scheme -in 'http','https','socks5','socks5h') {
        $envConfig[$key] = $uri.GetLeftPart([UriPartial]::Authority)
    }
}
$configDir = Join-Path $env:USERPROFILE '.gemini\config'
$configPath = Join-Path $configDir 'mcp_config.json'
[IO.Directory]::CreateDirectory($configDir) | Out-Null
$present = [IO.File]::Exists($configPath)
$original = if ($present) { [IO.File]::ReadAllText($configPath) } else { '' }
$config = if ([string]::IsNullOrWhiteSpace($original)) { [pscustomobject]@{} } else { ConvertFrom-Json -InputObject $original -ErrorAction Stop }
if (-not ($config -is [pscustomobject])) { throw 'Expected an MCP configuration object.' }
if (-not $config.PSObject.Properties['mcpServers']) {
    $config | Add-Member NoteProperty mcpServers ([pscustomobject]@{})
}
if (-not ($config.mcpServers -is [pscustomobject])) { throw 'Expected an mcpServers object.' }
$scriptPath = Join-Path $PSScriptRoot 'worker.py'
# Let Antigravity distinguish worker versions when it refreshes its MCP settings.
$envConfig['CODEX_WORKER_REVISION'] = (Get-FileHash -LiteralPath $scriptPath -Algorithm SHA256).Hash
$entry = [ordered]@{
    command = $python
    args = @('-I','-B','-X','utf8',$scriptPath)
    env = $envConfig
    timeoutSeconds = 1860
}
$prior = $config.mcpServers.PSObject.Properties['codex_worker']
if ($prior -and $scriptPath -notin $prior.Value.args) { throw 'A different server already uses codex_worker.' }
$config.mcpServers | Add-Member NoteProperty codex_worker $entry -Force
$new = $config | ConvertTo-Json -Depth 100
if ($present -and $new -ceq $original) {
    Write-Output "codex_worker registration is current in $configPath"
    return
}
$tmp = Join-Path $configDir ('.codex_worker_' + [Guid]::NewGuid() + '.tmp')
try {
    [IO.File]::WriteAllText($tmp, $new, [Text.UTF8Encoding]::new($false))
    if ($present) {
        if ([IO.File]::ReadAllText($configPath) -cne $original) { throw 'Configuration changed; rerun installer.' }
        $backup = "$configPath.codex-worker.$([DateTime]::UtcNow.ToString('yyyyMMddHHmmssfff')).bak"
        [IO.File]::Replace($tmp, $configPath, $backup)
    } else {
        [IO.File]::Move($tmp, $configPath)
    }
} finally {
    if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) }
}
Write-Output "Registered codex_worker in $configPath"
