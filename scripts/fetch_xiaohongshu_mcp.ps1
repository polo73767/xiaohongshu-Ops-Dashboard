$ErrorActionPreference = 'Stop'
$target = Join-Path $PSScriptRoot '..\third_party\xiaohongshu-mcp'
if (Test-Path $target) { throw "Target already exists: $target" }
New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
git clone --depth 1 https://github.com/xpzouying/xiaohongshu-mcp.git $target
git -C $target rev-parse HEAD | Set-Content (Join-Path $target '.pinned-commit')
