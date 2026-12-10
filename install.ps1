[CmdletBinding(DefaultParameterSetName='Install')]
param(
    [Parameter(ParameterSetName='Install')]
    [string]$CodexExe,
    [Parameter(Mandatory, ParameterSetName='Register')]
    [string]$RegisterProject,
    [Parameter(Mandatory, ParameterSetName='Register')]
    [string]$ProjectPath,
    [Parameter(Mandatory, ParameterSetName='Unregister')]
    [string]$UnregisterProject,
    [Parameter(Mandatory, ParameterSetName='List')]
    [switch]$ListProjects
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$configDir = Join-Path $env:USERPROFILE '.gemini\config'
$projectsFile = if ($env:CODEX_WORKER_PROJECTS_FILE) { $env:CODEX_WORKER_PROJECTS_FILE } else { Join-Path $configDir 'codex_worker_projects.json' }
$projectsDir = if ($env:CODEX_WORKER_PROJECTS_DIR) { $env:CODEX_WORKER_PROJECTS_DIR } else { Join-Path (Split-Path -Parent $PSScriptRoot) 'projects' }
$stateDir = if ($env:CODEX_WORKER_STATE_DIR) { $env:CODEX_WORKER_STATE_DIR } else { Join-Path $PSScriptRoot 'state' }
if ($PSCmdlet.ParameterSetName -ne 'Install') {
    # Use only the standard library, including Python's Unicode casefold used by the worker.
    $runtime = if ([IO.File]::Exists($python)) { $python } else { 'python' }
    $registryArgs = @($PSCmdlet.ParameterSetName, $projectsFile, $projectsDir)
    if ($RegisterProject) { $registryArgs += $RegisterProject, $ProjectPath }
    if ($UnregisterProject) { $registryArgs += $UnregisterProject }
    @'
import json
import msvcrt
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

action, file, managed, *args = sys.argv[1:]
file = Path(file).absolute()

def read():
    try:
        mapping = json.loads(file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(mapping, dict) or not all(isinstance(p, str) and Path(p).is_absolute() for p in mapping.values()):
        sys.exit("Expected a JSON object mapping aliases to absolute paths.")
    if len({k.casefold() for k in mapping}) != len(mapping):
        sys.exit("Conflicting aliases in registry.")
    return mapping

if action == "List":
    print(json.dumps(read(), ensure_ascii=False, indent=2))
    sys.exit()
name = args[0]
if (not re.fullmatch(r"[\w\-][\w .\-]{0,79}", name) or name.endswith((" ", ".")) or Path(name).is_reserved()):
    sys.exit("Invalid project alias.")
file.parent.mkdir(parents=True, exist_ok=True)
with Path(str(file) + ".lock").open("a+b") as lock:
    lock.seek(0)
    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
    mapping = read()
    canonical = next((k for k in mapping if k.casefold() == name.casefold()), None)
    if action == "Register":
        target = Path(args[1]).resolve(strict=True)
        if not target.is_dir():
            sys.exit("ProjectPath must be a directory.")
        root = Path(managed)
        if root.is_dir() and any(p.name.casefold() == name.casefold() for p in root.iterdir()):
            sys.exit("Alias conflicts with a managed project.")
        if canonical and Path(mapping[canonical]) != target:
            sys.exit("Alias already registered to another path. Unregister it first.")
        mapping[canonical or name] = str(target)
    else:
        if canonical is None:
            sys.exit("Unknown registered project.")
        del mapping[canonical]
    with NamedTemporaryFile(dir=file.parent, delete=False) as temp:
        path = Path(temp.name)
    try:
        path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(path, file)
    finally:
        path.unlink(missing_ok=True)
print(str(file))
'@ | & $runtime -I -B -X utf8 - @registryArgs
    if ($LASTEXITCODE) { throw 'Project registry operation failed.' }
    return
}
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
        $package = Get-AppxPackage -Name 'OpenAI.Codex' | Sort-Object { [version]$_.Version } -Descending | Select-Object -First 1
        if ($package) { $CodexExe = Join-Path $package.InstallLocation 'app\resources\codex.exe' }
    }
}
if (-not $CodexExe -or -not (Test-Path -LiteralPath $CodexExe -PathType Leaf)) {
    throw 'Pass the absolute path to the native Codex CLI with -CodexExe.'
}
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
$prior = $config.mcpServers.PSObject.Properties['codex_worker']
if ($prior -and $scriptPath -notin $prior.Value.args) { throw 'A different server already uses codex_worker.' }
$envConfig = [ordered]@{ CODEX_WORKER_CLI = (Resolve-Path -LiteralPath $CodexExe).Path }
# Persist explicit overrides for hosts launched outside this shell.
if ($env:CODEX_WORKER_PROJECTS_FILE) { $envConfig['CODEX_WORKER_PROJECTS_FILE'] = [IO.Path]::GetFullPath($projectsFile) }
if ($env:CODEX_WORKER_PROJECTS_DIR) { $envConfig['CODEX_WORKER_PROJECTS_DIR'] = [IO.Path]::GetFullPath($projectsDir) }
if ($env:CODEX_WORKER_STATE_DIR) { $envConfig['CODEX_WORKER_STATE_DIR'] = [IO.Path]::GetFullPath($stateDir) }
# Antigravity launched from the Start menu may not inherit a terminal's local proxy.
foreach ($key in 'HTTPS_PROXY','HTTP_PROXY','ALL_PROXY') {
    $value = [Environment]::GetEnvironmentVariable($key)
    if ([string]::IsNullOrWhiteSpace($value) -and $prior -and $prior.Value.env -and $prior.Value.env.PSObject.Properties[$key]) {
        $value = [string]$prior.Value.env.PSObject.Properties[$key].Value
    }
    $uri = $null
    if (-not [string]::IsNullOrWhiteSpace($value) -and [Uri]::TryCreate([string]$value, [UriKind]::Absolute, [ref]$uri) -and $uri.IsLoopback -and
        -not $uri.UserInfo -and $uri.Port -gt 0 -and $uri.Scheme -in 'http','https','socks5','socks5h') {
        $envConfig[$key] = $uri.GetLeftPart([UriPartial]::Authority)
    }
}
# Let Antigravity distinguish worker versions when it refreshes its MCP settings.
$envConfig['CODEX_WORKER_REVISION'] = (Get-FileHash -LiteralPath $scriptPath -Algorithm SHA256).Hash
$entry = [ordered]@{
    command = $python
    args = @('-I','-B','-X','utf8',$scriptPath)
    env = $envConfig
    timeoutSeconds = 1860
}
$config.mcpServers | Add-Member NoteProperty codex_worker $entry -Force
$new = $config | ConvertTo-Json -Depth 100
if ($present -and $new -ceq $original) {
    Write-Output "codex_worker registration is current in $configPath"
} else {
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
}

# Native plugin discovery scans each entry's immediate children.
$pluginsPath = Join-Path $configDir 'plugins.json'
@'
import json
import msvcrt
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


def register_plugin(config, root):
    if not isinstance(config, dict):
        sys.exit("Expected a JSON object in plugins.json.")
    entries = config.setdefault("entries", [])
    if not isinstance(entries, list):
        sys.exit("Expected an entries array in plugins.json.")

    parent, leaf = root.parent, root.name
    matches = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        source = Path(entry["path"]).expanduser()
        if not source.is_absolute() or source.resolve() != parent:
            continue
        for key in ("include_only", "exclude"):
            if key in entry and not isinstance(entry[key], list):
                sys.exit(f"Expected an array for {key} in the plugins.json entry for {parent}.")
        if leaf in entry.get("exclude", []):
            sys.exit(f"plugins.json conflict: {leaf} is listed in exclude for {parent}. Resolve it before retrying.")
        matches.append(entry)

    if any("include_only" not in entry or leaf in entry["include_only"] for entry in matches):
        return False
    if matches:
        matches[0]["include_only"].append(leaf)
    else:
        entries.append({"path": parent.as_posix(), "include_only": [leaf]})
    return True


file = Path(sys.argv[1])
root = Path(sys.argv[2]).resolve()
with Path(str(file) + ".lock").open("a+b") as lock:
    lock.seek(0)
    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
    try:
        config = json.loads(file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        config = {}
    changed = register_plugin(config, root)
    if changed:
        with NamedTemporaryFile(dir=file.parent, delete=False) as temp:
            path = Path(temp.name)
        try:
            path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            os.replace(path, file)
        finally:
            path.unlink(missing_ok=True)

print(f"Registered {root.name} in {file}" if changed else f"Plugin registration is current in {file}")
'@ | & $python -I -B -X utf8 - $pluginsPath $PSScriptRoot
if ($LASTEXITCODE) { throw 'Plugin registration failed. See plugins.json diagnostics above.' }
