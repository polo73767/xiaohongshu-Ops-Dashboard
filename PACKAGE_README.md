# XiaoHongShu Local Workbench - Source Archive

This package is for GitHub backup or source-code archival. It does not include API keys, local database records, browser cookies, or your Xiaohongshu login session.

## Start

1. Install Python and Go 1.24+.
2. Run `START_MCP_LOGIN.cmd` once and finish Xiaohongshu login in the visible browser.
3. Run `START_MCP_SERVICE.cmd` and keep that window open.
4. Run `START_WORKBENCH.cmd` and open `http://127.0.0.1:8787`.
5. In the workbench settings page, enter your own DeepSeek/API configuration.

## Not Included

- `data\workbench.db`
- `data\go-build`
- `third_party\xiaohongshu-mcp\cookies.json`
- `third_party\xiaohongshu-mcp\cookies`
- local `tools\go`
- API keys or browser login state
