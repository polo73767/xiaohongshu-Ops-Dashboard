param(
  [ValidateSet('login', 'service')]
  [string]$Mode = 'service',
  [string]$BrowserBinary = ''
)

$ErrorActionPreference = 'Stop'
$env:GOPROXY = if ($env:GOPROXY) { $env:GOPROXY } else { 'https://goproxy.cn,direct' }
$workspace = Join-Path $PSScriptRoot '..'
$env:GOCACHE = Join-Path $workspace 'data\go-build'
New-Item -ItemType Directory -Force $env:GOCACHE | Out-Null
$root = Join-Path $PSScriptRoot '..\third_party\xiaohongshu-mcp'
$portableGo = Join-Path $PSScriptRoot '..\tools\go\bin\go.exe'
if (-not (Test-Path (Join-Path $root 'go.mod'))) { throw "MCP source not found: $root" }
if (Test-Path $portableGo) { $go = $portableGo } elseif (Get-Command go -ErrorAction SilentlyContinue) { $go = 'go' } else { throw 'Go 1.24+ is required. Install Go or place the portable release in tools\go.' }

Set-Location $root
$edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
if (-not $BrowserBinary -and (Test-Path -LiteralPath $edge)) { $BrowserBinary = $edge }
$binArgs = @()
if ($BrowserBinary) { $binArgs = @('-bin', $BrowserBinary) }
if ($Mode -eq 'login') {
  & $go run -buildvcs=false .\cmd\login @binArgs
} else {
  & $go run -buildvcs=false . -headless=false -port :18060 @binArgs
}
