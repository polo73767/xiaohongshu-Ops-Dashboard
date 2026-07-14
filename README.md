# 小红书本地运营工作台

本地单账号运营控制台：爆款采集、分析知识库、草稿生成、审核发布和私信 RAG 建议回复。

## 运行

```powershell
python -m pip install -r requirements.txt
python app.py
```

访问 `http://127.0.0.1:8787`。项目自带无构建依赖的本地控制台；如需使用 React 版本，可额外执行 `npm.cmd --prefix frontend install` 和 `npm.cmd --prefix frontend run build`。首次请在“设置”保存 DeepSeek、图像 API 和本地 MCP 地址。后端仅监听本机回环地址。

## MCP 安装

上游源码已整理至 `third_party/xiaohongshu-mcp`。安装 Go 1.24+ 后，先执行 `./scripts/start_xiaohongshu_mcp.ps1 -Mode login` 完成扫码登录，再执行 `./scripts/start_xiaohongshu_mcp.ps1 -Mode service` 启动可见浏览器模式。控制台通过 `http://127.0.0.1:18060/mcp` 连接。

私信页面目前提供 RAG 建议与人工接管队列；网页私信读取适配器需要在目标账号登录且页面选择器验证通过后启用。
