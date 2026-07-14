"""Local-only XiaoHongShu operations workbench backend."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "workbench.db"
STATIC = ROOT / "frontend" / "dist" if (ROOT / "frontend" / "dist").exists() else ROOT / "web"
LOCK = threading.Lock()
COLLECTION_INTERVAL_SECONDS = 15
DETAIL_INTERVAL_SECONDS = 5
RISK_COOLDOWN_SECONDS = 30 * 60
RISK = re.compile(r"退款|投诉|赔偿|价格|报价|付款|转账|微信|手机号|身份证|地址|医疗|治病|法律|律师|金融|投资|威胁|举报|骗子|滚", re.I)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def protect_secret(value: str) -> str:
    """Use Windows DPAPI; values from a non-Windows dev host stay explicitly plain."""
    if not value or value.startswith("dpapi:"):
        return value
    if os.name != "nt":
        return "plain:" + value
    raw = value.encode("utf-8")
    source = ctypes.create_string_buffer(raw)
    incoming = _DataBlob(len(raw), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
    outgoing = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(incoming), None, None, None, None, 0, ctypes.byref(outgoing)):
        raise OSError("Windows DPAPI encryption failed")
    try:
        return "dpapi:" + base64.b64encode(ctypes.string_at(outgoing.pbData, outgoing.cbData)).decode()
    finally:
        ctypes.windll.kernel32.LocalFree(outgoing.pbData)


def unprotect_secret(value: str) -> str:
    if not value.startswith("dpapi:"):
        return value.removeprefix("plain:")
    raw = base64.b64decode(value[6:])
    source = ctypes.create_string_buffer(raw)
    incoming = _DataBlob(len(raw), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
    outgoing = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(incoming), None, None, None, None, 0, ctypes.byref(outgoing)):
        raise OSError("Windows DPAPI decryption failed")
    try:
        return ctypes.string_at(outgoing.pbData, outgoing.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(outgoing.pbData)


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def conn() -> sqlite3.Connection:
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    return db


def init_db() -> None:
    with conn() as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, keyword TEXT NOT NULL, target_count INTEGER NOT NULL, sort_by TEXT NOT NULL, status TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS task_logs(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY, title TEXT, content TEXT, author TEXT, source_url TEXT, raw_json TEXT NOT NULL, analysis_json TEXT, created_at TEXT NOT NULL);
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(title, content, domain UNINDEXED, entity_id UNINDEXED);
        CREATE TABLE IF NOT EXISTS knowledge(id TEXT PRIMARY KEY, domain TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, seed_key TEXT);
        CREATE TABLE IF NOT EXISTS drafts(id TEXT PRIMARY KEY, topic TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL, cover_prompt TEXT NOT NULL, cover_path TEXT, sources TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT, snapshot TEXT);
        CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY, sender TEXT NOT NULL, content TEXT NOT NULL, suggestion TEXT NOT NULL, citations TEXT NOT NULL, risk TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
        """)
        try: db.execute("ALTER TABLE drafts ADD COLUMN cover_path TEXT")
        except sqlite3.OperationalError: pass
        try: db.execute("ALTER TABLE drafts ADD COLUMN publish_error TEXT")
        except sqlite3.OperationalError: pass
        for statement in (
            "ALTER TABLE tasks ADD COLUMN stage TEXT NOT NULL DEFAULT 'queued'",
            "ALTER TABLE tasks ADD COLUMN current_note TEXT",
            "ALTER TABLE tasks ADD COLUMN last_error TEXT",
            "ALTER TABLE tasks ADD COLUMN sort_verified TEXT",
            "ALTER TABLE notes ADD COLUMN task_id TEXT",
            "ALTER TABLE notes ADD COLUMN detail_json TEXT",
            "ALTER TABLE notes ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'pending'",
            "ALTER TABLE notes ADD COLUMN analysis_error TEXT",
            "ALTER TABLE notes ADD COLUMN analyzed_at TEXT",
            "ALTER TABLE knowledge ADD COLUMN seed_key TEXT",
            "ALTER TABLE knowledge ADD COLUMN source_note_id TEXT",
            "ALTER TABLE drafts ADD COLUMN source_mode TEXT NOT NULL DEFAULT 'matched'",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_seed_key ON knowledge(seed_key) WHERE seed_key IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_source_note ON knowledge(source_note_id) WHERE source_note_id IS NOT NULL",
        ):
            try: db.execute(statement)
            except sqlite3.OperationalError: pass


def rows(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with conn() as db:
        return [dict(r) for r in db.execute(sql, params).fetchall()]


def scalar(sql: str, params: tuple[Any, ...] = ()) -> Any:
    with conn() as db:
        r = db.execute(sql, params).fetchone()
        return r[0] if r else 0


def candidate_metadata(item: dict[str, Any], feed_id: str) -> tuple[str, str, str, str]:
    card = item.get("noteCard") or item.get("note_card") or {}
    user = card.get("user") or item.get("user") or {}
    title = str(item.get("title") or card.get("displayTitle") or card.get("display_title") or "").strip()
    author = str(item.get("author") or user.get("nickname") or user.get("nickName") or "").strip()
    content = str(item.get("desc") or card.get("desc") or "").strip()
    token = item.get("xsecToken") or item.get("xsec_token")
    source_url = str(item.get("url") or (f"https://www.xiaohongshu.com/explore/{feed_id}?xsec_token={token}" if token else ""))
    return title or f"笔记 {feed_id[-8:]}", author or "未知作者", content, source_url


def normalize_existing_notes() -> None:
    for note in rows("SELECT id,title,author,content,source_url,raw_json FROM notes"):
        try:
            item = json.loads(note["raw_json"])
        except json.JSONDecodeError:
            continue
        title, author, content, source_url = candidate_metadata(item, note["id"])
        with conn() as db:
            db.execute(
                "UPDATE notes SET title=?,author=?,content=?,source_url=?,analysis_status=CASE WHEN analysis_error LIKE '%asyncio.run() cannot be called%' THEN 'pending' ELSE analysis_status END,analysis_error=CASE WHEN analysis_error LIKE '%asyncio.run() cannot be called%' THEN NULL ELSE analysis_error END WHERE id=?",
                (title, author, content, source_url, note["id"]),
            )


def get_settings(raw: bool = False) -> dict[str, str]:
    result = {r["key"]: r["value"] for r in rows("SELECT key,value FROM settings")}
    for key in list(result):
        if "api_key" in key:
            try:
                result[key] = unprotect_secret(result[key])
            except OSError:
                # DPAPI 密钥绑定到 Windows 用户上下文。单个失效密钥不能阻断本地 MCP、
                # 任务日志或其他非模型功能；用户可在设置页重新录入该密钥。
                result[key] = ""
    if raw:
        return result
    return {k: ("••••••••" if "key" in k and v else v) for k, v in result.items()}


def log(task_id: str, message: str, level: str = "info") -> None:
    with conn() as db:
        db.execute("INSERT INTO task_logs(task_id,level,message,created_at) VALUES(?,?,?,?)", (task_id, level, message, now()))


def update_task(task_id: str, *, status: str | None = None, stage: str | None = None, current_note: str | None = None, error: str | None = None, sort_verified: str | None = None) -> None:
    fields, values = ["updated_at=?"], [now()]
    for key, value in (("status", status), ("stage", stage), ("current_note", current_note), ("last_error", error), ("sort_verified", sort_verified)):
        if value is not None:
            fields.append(f"{key}=?"); values.append(value)
    values.append(task_id)
    with conn() as db: db.execute(f"UPDATE tasks SET {','.join(fields)} WHERE id=?", tuple(values))


async def mcp_call(tool: str, arguments: dict[str, Any]) -> Any:
    url = get_settings(True).get("mcp_url", "http://127.0.0.1:18060/mcp")
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    initialize = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "xhs-local-workbench", "version": "0.1.0"}}}

    def decode(response: httpx.Response) -> dict[str, Any]:
        if "text/event-stream" not in response.headers.get("content-type", ""):
            return response.json()
        events = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(events[-1]) if events else {}

    started = datetime.now()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
            response = await client.post(url, json=initialize, headers=headers)
            response.raise_for_status()
            session_id = response.headers.get("mcp-session-id")
            if session_id: headers["Mcp-Session-Id"] = session_id
            initialized = await client.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, headers=headers)
            initialized.raise_for_status()
            payload = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
        body = decode(response)
    except httpx.HTTPError as exc:
        elapsed = (datetime.now() - started).total_seconds()
        response = getattr(exc, "response", None)
        detail = response.text[:500] if response is not None else ""
        raise RuntimeError(f"MCP {tool} 请求失败（{type(exc).__name__}，{elapsed:.1f}s，HTTP {getattr(response, 'status_code', '无')}）：{detail or str(exc) or '无响应'}") from exc
    if body.get("error"):
        raise RuntimeError(body["error"].get("message", "MCP 调用失败"))
    result = body.get("result", {})
    if result.get("isError"):
        text = " ".join(str(item.get("text", "")) for item in result.get("content", []) if isinstance(item, dict))
        raise RuntimeError(text or f"MCP {tool} 返回业务错误")
    return result


def deepseek(prompt: str) -> str:
    """Call the configured DeepSeek-compatible endpoint without exposing secrets."""
    cfg = get_settings(True)
    key, base = cfg.get("deepseek_api_key"), cfg.get("deepseek_base_url", "")
    if not key or not base:
        raise RuntimeError("未配置 DeepSeek Base URL 或 API Key，请在设置页保存后重试")
    try:
        if base.rstrip("/").endswith("/anthropic"):
            response = httpx.post(
                base.rstrip("/") + "/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                json={"model": cfg.get("deepseek_model", "deepseek-chat"), "max_tokens": 2500, "messages": [{"role": "user", "content": prompt}], "temperature": 0.8},
                timeout=60,
            )
            response.raise_for_status()
            content = response.json().get("content", [])
            text = "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
        else:
            response = httpx.post(
                base.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": cfg.get("deepseek_model", "deepseek-chat"), "messages": [{"role": "user", "content": prompt}], "temperature": 0.8},
                timeout=60,
            )
            response.raise_for_status()
            text = str(response.json()["choices"][0]["message"]["content"])
        if not text.strip():
            raise RuntimeError("DeepSeek 返回了空内容")
        return text.strip()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:300].replace(key, "***")
        raise RuntimeError(f"DeepSeek 请求失败（HTTP {exc.response.status_code}）：{detail}") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("DeepSeek 返回格式无法识别，请检查 Base URL 协议与模型设置") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"DeepSeek 连接失败：{type(exc).__name__}") from exc


def json_from_model(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I)
    value = json.loads(cleaned)
    if not isinstance(value, dict):
        raise ValueError("模型没有返回 JSON 对象")
    return value


def mcp_json(result: Any) -> dict[str, Any]:
    content = result.get("content", []) if isinstance(result, dict) else []
    text = "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("MCP 详情返回不是 JSON 对象")
    return value


async def fetch_note_detail(note_id: str) -> dict[str, Any]:
    record = rows("SELECT * FROM notes WHERE id=?", (note_id,))
    if not record:
        raise ValueError("笔记不存在")
    note = record[0]
    raw = json.loads(note["raw_json"])
    detail = json.loads(note["detail_json"]) if note.get("detail_json") else None
    if detail:
        return detail
    token = raw.get("xsecToken") or raw.get("xsec_token")
    if not token:
        raise ValueError("该历史候选笔记缺少 xsec_token，无法安全读取详情")
    detail = mcp_json(await mcp_call("get_feed_detail", {"feed_id": note_id, "xsec_token": token, "load_all_comments": False}))
    detail_title, detail_author, detail_content, detail_url = candidate_metadata(detail, note_id)
    with conn() as db:
        db.execute("UPDATE notes SET detail_json=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), note_id))
        db.execute(
            "UPDATE notes SET title=?,author=?,content=?,source_url=? WHERE id=?",
            (detail_title, detail_author, detail_content, detail_url or note["source_url"], note_id),
        )
    return detail


async def analyze_note(note_id: str, fetch_detail: bool = True) -> None:
    record = rows("SELECT * FROM notes WHERE id=?", (note_id,))
    if not record:
        raise ValueError("笔记不存在")
    note = record[0]
    raw = json.loads(note["raw_json"])
    with conn() as db:
        db.execute("UPDATE notes SET analysis_status='analyzing',analysis_error=NULL WHERE id=?", (note_id,))
    try:
        detail = await fetch_note_detail(note_id) if fetch_detail else (json.loads(note["detail_json"]) if note.get("detail_json") else None)
        source = detail or raw
        prompt = """你是小红书内容研究员。只依据以下笔记资料，输出 JSON 对象，字段必须包含：
target_audience, topic, title_hook, cover, content_structure, interaction_signals,
comment_needs, reusable_strategy, risk, citations。citations 为引用原文片段数组。
不得编造互动数据或业务事实。笔记资料：""" + json.dumps(source, ensure_ascii=False)[:12000]
        analysis = json_from_model(deepseek(prompt))
        summary = "\n".join(f"{key}：{analysis.get(key, '')}" for key in ("target_audience", "topic", "title_hook", "cover", "content_structure", "interaction_signals", "comment_needs", "reusable_strategy", "risk"))
        knowledge_id = str(uuid.uuid4())
        with conn() as db:
            db.execute("UPDATE notes SET analysis_json=?,analysis_status='completed',analysis_error=NULL,analyzed_at=? WHERE id=?", (json.dumps(analysis, ensure_ascii=False), now(), note_id))
            existing = db.execute("SELECT id FROM knowledge WHERE source_note_id=?", (note_id,)).fetchone()
            if existing:
                db.execute("UPDATE knowledge SET title=?,content=?,created_at=? WHERE id=?", (f"采集洞察：{note['title'] or note_id}", summary, now(), existing["id"]))
                db.execute("DELETE FROM knowledge_fts WHERE entity_id=?", (existing["id"],))
                knowledge_id = existing["id"]
            db.execute("INSERT OR REPLACE INTO knowledge(id,domain,title,content,created_at,seed_key,source_note_id) VALUES(?,?,?,?,?,?,?)", (knowledge_id, "爆款分析", f"采集洞察：{note['title'] or note_id}", summary, now(), None, note_id))
            db.execute("INSERT INTO knowledge_fts(title,content,domain,entity_id) VALUES(?,?,?,?)", (f"采集洞察：{note['title'] or note_id}", summary, "爆款分析", knowledge_id))
    except Exception as exc:
        with conn() as db:
            db.execute("UPDATE notes SET analysis_status='failed',analysis_error=? WHERE id=?", (str(exc)[:1000], note_id))
        raise


def wait_until_task_runnable(task_id: str) -> bool:
    while True:
        status = rows("SELECT status FROM tasks WHERE id=?", (task_id,))[0]["status"]
        if status == "cancelled":
            return False
        if status != "paused":
            return True
        threading.Event().wait(1)


def wait_for_next_detail(task_id: str) -> bool:
    for _ in range(DETAIL_INTERVAL_SECONDS):
        if not wait_until_task_runnable(task_id):
            return False
        threading.Event().wait(1)
    return wait_until_task_runnable(task_id)


def task_worker(task_id: str) -> None:
    record = rows("SELECT * FROM tasks WHERE id=?", (task_id,))[0]
    update_task(task_id, stage="connecting")
    log(task_id, "正在连接本地 MCP 服务")
    update_task(task_id, stage="opening_search")
    log(task_id, f"打开搜索页：关键词「{record['keyword']}」，排序：{record['sort_by']}")
    sort_map = {"latest": "最新", "most_liked": "最多点赞", "most_commented": "最多评论"}
    try:
        update_task(task_id, stage="applying_sort")
        result = asyncio.run(mcp_call("search_feeds", {"keyword": record["keyword"], "filters": {"sort_by": sort_map[record["sort_by"]]}}))
        update_task(task_id, sort_verified=sort_map[record["sort_by"]])
        log(task_id, f"已验证排序：{sort_map[record['sort_by']]}")
        update_task(task_id, stage="reading_candidates")
        content = result.get("content", []) if isinstance(result, dict) else []
        text = "\n".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
        if not text:
            raise RuntimeError("MCP search_feeds 返回空响应，无法判断是否真正无结果")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"MCP search_feeds 返回体不是有效 JSON：{text[:300]}") from exc
        if isinstance(parsed, dict):
            if "feeds" not in parsed:
                raise RuntimeError(f"MCP search_feeds 返回体缺少 feeds 字段：{text[:300]}")
            candidates = parsed["feeds"]
            reported_count = parsed.get("count")
        elif isinstance(parsed, list):
            candidates = parsed
            reported_count = len(parsed)
        else:
            raise RuntimeError(f"MCP search_feeds 返回体类型异常：{type(parsed).__name__}")
        if not isinstance(candidates, list):
            raise RuntimeError("MCP search_feeds 的 feeds 字段不是数组")
        log(task_id, f"MCP 返回计数：{reported_count}；解析候选：{len(candidates)}")
        log(task_id, f"搜索完成，收到 {len(candidates)} 条候选笔记")
        detail_note_ids: list[tuple[str, str]] = []
        for index, item in enumerate(candidates[:record["target_count"]]):
            if not wait_until_task_runnable(task_id):
                log(task_id, "任务已取消")
                return
            title, author, content, source_url = candidate_metadata(item, str(item.get("id") or item.get("feed_id") or item.get("note_id") or uuid.uuid4()))
            update_task(task_id, stage="saving_note", current_note=title)
            log(task_id, f"正在处理：{title}")
            feed_id = str(item.get("id") or item.get("feed_id") or item.get("note_id") or uuid.uuid4())
            with conn() as db:
                db.execute("INSERT OR IGNORE INTO notes(id,title,content,author,source_url,raw_json,created_at,task_id) VALUES(?,?,?,?,?,?,?,?)", (feed_id, title, content, author, source_url, json.dumps(item, ensure_ascii=False), now(), task_id))
            if index:
                update_task(task_id, stage="waiting_detail", current_note=title)
                log(task_id, f"等待 {DETAIL_INTERVAL_SECONDS} 秒后读取下一篇详情，避免请求过快")
                if not wait_for_next_detail(task_id):
                    log(task_id, "任务已取消")
                    return
            update_task(task_id, stage="fetching_detail", current_note=title)
            log(task_id, "立即读取图文详情、图片与互动指标（不加载完整评论）")
            try:
                asyncio.run(fetch_note_detail(feed_id))
                with conn() as db:
                    db.execute("UPDATE tasks SET completed=completed+1,updated_at=? WHERE id=?", (now(), task_id))
                detail_note_ids.append((feed_id, title))
                log(task_id, f"详情已保存，等待 AI 分析：{title}")
            except Exception as exc:
                with conn() as db:
                    db.execute("UPDATE tasks SET failed=failed+1,updated_at=? WHERE id=?", (now(), task_id))
                log(task_id, f"详情抓取失败，已保留待重试记录：{exc}", "warning")
        for feed_id, title in detail_note_ids:
            if not wait_until_task_runnable(task_id):
                log(task_id, "任务已取消")
                return
            update_task(task_id, stage="analyzing", current_note=title)
            log(task_id, f"开始 AI 分析并写入知识库：{title}")
            try:
                asyncio.run(analyze_note(feed_id, fetch_detail=False))
                log(task_id, f"已完成 AI 分析与知识库入库：{title}")
            except Exception as exc:
                log(task_id, f"AI 分析失败，详情已保留可手动重试：{exc}", "warning")
        completed = scalar("SELECT completed FROM tasks WHERE id=?", (task_id,))
        state = "completed" if completed >= record["target_count"] else "partial"
        with conn() as db:
            db.execute("UPDATE tasks SET status=?,stage='completed',current_note=NULL,updated_at=? WHERE id=?", (state, now(), task_id))
        log(task_id, "采集完成" if state == "completed" else "候选不足，任务部分完成", "warning" if state == "partial" else "info")
    except Exception as exc:
        if rows("SELECT status FROM tasks WHERE id=?", (task_id,))[0]["status"] != "cancelled":
            with conn() as db:
                db.execute("UPDATE tasks SET status='failed',stage='failed',last_error=?,failed=failed+1,updated_at=? WHERE id=?", (str(exc)[:1000], now(), task_id))
            log(task_id, f"MCP 连接或调用失败：{exc}", "error")


class CollectRequest(BaseModel):
    keyword: str = Field(min_length=1, max_length=100)
    target_count: int = Field(ge=1, le=100)
    sort_by: Literal["latest", "most_liked", "most_commented"]


class KnowledgeRequest(BaseModel):
    domain: Literal["品牌资料", "FAQ", "产品/服务政策"]
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=10000)


class DraftRequest(BaseModel):
    topic: str = Field(min_length=2, max_length=300)
    cover_path: str = Field(default="", max_length=1000)
class MessageRequest(BaseModel): sender: str = Field(min_length=1, max_length=100); content: str = Field(min_length=1, max_length=3000)
class SettingsRequest(BaseModel):
    deepseek_base_url: str = ""; deepseek_api_key: str = ""; deepseek_model: str = "deepseek-chat"
    image_base_url: str = ""; image_api_key: str = ""; image_model: str = ""; mcp_url: str = "http://127.0.0.1:18060/mcp"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    normalize_existing_notes()
    yield


app = FastAPI(title="小红书本地运营工作台", lifespan=lifespan)


@app.get("/api/dashboard")
async def dashboard() -> dict[str, Any]:
    online = False
    try:
        mcp_url = get_settings(True).get("mcp_url", "http://127.0.0.1:18060/mcp")
        health_url = mcp_url.removesuffix("/mcp").rstrip("/") + "/health"
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(health_url)
            response.raise_for_status()
        online = True
    except Exception:
        pass
    return {"tasks_total": scalar("SELECT count(*) FROM tasks"), "notes_total": scalar("SELECT count(*) FROM notes"), "pending_drafts": scalar("SELECT count(*) FROM drafts WHERE status='draft'"), "handoff_messages": scalar("SELECT count(*) FROM messages WHERE status='handoff'"), "mcp_online": online}


@app.get("/api/tasks")
async def tasks() -> list[dict[str, Any]]:
    result = rows("SELECT * FROM tasks ORDER BY created_at DESC")
    for item in result:
        item["logs"] = rows("SELECT * FROM task_logs WHERE task_id=? ORDER BY id DESC", (item["id"],))[::-1]
        item["notes"] = rows("SELECT id,title,author,source_url,created_at FROM notes WHERE task_id=? ORDER BY created_at DESC LIMIT 6", (item["id"],))
    return result


@app.post("/api/tasks")
async def create_task(body: CollectRequest, background: BackgroundTasks) -> dict[str, str]:
    if scalar("SELECT count(*) FROM tasks WHERE status IN ('queued','running','paused')"):
        raise HTTPException(409, "已有采集任务正在运行或暂停，请完成或取消后再创建")
    current = datetime.now(timezone.utc).astimezone()
    recent = rows("SELECT created_at,updated_at,last_error FROM tasks ORDER BY created_at DESC LIMIT 20")
    for item in recent:
        error = item.get("last_error") or ""
        if any(marker in error for marker in ("请求过于频繁", "Security Verification", "安全验证")):
            risk_time = datetime.fromisoformat(item["updated_at"])
            remaining = RISK_COOLDOWN_SECONDS - int((current - risk_time).total_seconds())
            if remaining > 0:
                raise HTTPException(429, f"平台风控冷却中，请约 {remaining // 60 + 1} 分钟后再试")
    if recent:
        last_created = datetime.fromisoformat(recent[0]["created_at"])
        remaining = COLLECTION_INTERVAL_SECONDS - int((current - last_created).total_seconds())
        if remaining > 0:
            raise HTTPException(429, f"为避免请求过快，请 {remaining} 秒后再创建采集任务")
    task_id = str(uuid.uuid4())
    with conn() as db:
        db.execute("INSERT INTO tasks(id,keyword,target_count,sort_by,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (task_id, body.keyword, body.target_count, body.sort_by, "running", now(), now()))
    background.add_task(task_worker, task_id)
    return {"id": task_id}


@app.post("/api/tasks/{task_id}/{action}")
async def control_task(task_id: str, action: Literal["pause", "resume", "cancel"]) -> dict[str, str]:
    valid = {"pause": "paused", "resume": "running", "cancel": "cancelled"}
    if not rows("SELECT id FROM tasks WHERE id=?", (task_id,)): raise HTTPException(404, "任务不存在")
    with conn() as db: db.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (valid[action], now(), task_id))
    log(task_id, {"pause": "已暂停，当前笔记完成后停止", "resume": "已恢复", "cancel": "已取消"}[action])
    return {"status": valid[action]}


@app.get("/api/notes")
async def notes() -> list[dict[str, Any]]:
    result = rows("SELECT id,title,content,author,source_url,task_id,detail_json,analysis_json,analysis_status,analysis_error,analyzed_at,created_at FROM notes ORDER BY created_at DESC LIMIT 100")
    for item in result:
        try:
            detail = json.loads(item.pop("detail_json")) if item.get("detail_json") else {}
            note_detail = detail.get("note", detail) if isinstance(detail, dict) else {}
            images = note_detail.get("imageList", []) if isinstance(note_detail, dict) else []
            item["detail"] = {
                "image_count": len(images) if isinstance(images, list) else 0,
                "image_urls": [image.get("urlDefault") or image.get("urlPre") for image in images[:3] if isinstance(image, dict) and (image.get("urlDefault") or image.get("urlPre"))],
                "interactions": note_detail.get("interactInfo", {}) if isinstance(note_detail, dict) else {},
            }
        except (TypeError, json.JSONDecodeError):
            item["detail"] = {"image_count": 0, "image_urls": [], "interactions": {}}
        try:
            item["analysis"] = json.loads(item.pop("analysis_json")) if item.get("analysis_json") else None
        except json.JSONDecodeError:
            item["analysis"] = None
    return result


@app.post("/api/notes/analyze")
async def analyze_notes(note_ids: list[str]) -> dict[str, Any]:
    if not note_ids or len(note_ids) > 20:
        raise HTTPException(422, "请选择 1 至 20 条笔记分析")
    results: list[dict[str, str]] = []
    for index, note_id in enumerate(note_ids):
        if index:
            threading.Event().wait(COLLECTION_INTERVAL_SECONDS)
        try:
            await analyze_note(note_id)
            results.append({"id": note_id, "status": "completed"})
        except Exception as exc:
            results.append({"id": note_id, "status": "failed", "error": str(exc)})
    return {"results": results}


@app.get("/api/knowledge")
async def knowledge() -> list[dict[str, Any]]:
    return rows("SELECT * FROM knowledge ORDER BY created_at DESC LIMIT 100")


SEED_KNOWLEDGE = [
    ("viral-topic-audience", "爆款分析", "选题先于表达：明确一类人和一个具体问题", "选题应明确目标人群、使用场景和可获得的结果。优先选择高频、具体、可验证的问题，避免泛泛而谈。分析笔记时记录：谁在看、为什么现在看、看完会做什么。"),
    ("viral-title-hook", "爆款分析", "标题：价值前置、具体且不过度承诺", "标题在20字内优先呈现对象、收益或冲突点。可用清单、误区、步骤、对比、经验等结构；禁止绝对化、夸大效果和无法证明的承诺。"),
    ("viral-cover-hierarchy", "爆款分析", "封面：一眼看懂主题与收益", "封面只保留一个核心承诺和一条补充信息，文字层级清晰、对比足够、避免信息堆砌。封面与标题应表达同一主题，不使用诱导点击或误导画面。"),
    ("viral-content-structure", "爆款分析", "正文结构：结论、步骤、证据与行动", "推荐结构：开头说明适用人群和结论；中间给出3至5个可执行步骤或案例；结尾总结边界并邀请有价值的互动。段落短、要点清晰、避免搬运。"),
    ("viral-engagement", "爆款分析", "互动设计：提问而非诱导", "用与内容相关的开放问题引导评论，如询问读者的场景、困难或下一期主题。不要用虚假福利、互赞互关、站外导流等方式制造互动。"),
    ("viral-tags-review", "爆款分析", "标签与复盘：少而准，基于数据迭代", "标签与内容和受众直接相关，避免堆砌热门无关词。复盘标题、封面、完读、收藏、评论的信号，形成可验证的假设，不把单篇偶然表现当作规律。"),
    ("compliance-originality", "FAQ", "原创、素材与引用规范", "优先使用自有内容、已授权图片或可商用素材。引用他人观点需说明来源和改写价值；不得直接搬运笔记、图片或视频，也不得冒用身份或案例。"),
    ("compliance-claims", "FAQ", "宣传表达的安全边界", "避免绝对化、保证性、疗效性、收益性和时效性承诺。涉及专业资格、价格、政策、签证、法律、医疗或金融的问题，只提供一般信息并建议人工确认。"),
    ("comment-reply", "FAQ", "评论互动规范", "回复应礼貌、具体、基于已公开信息。无法确认的信息不要猜测；遇到投诉、辱骂、隐私、交易、价格或敏感承诺，停止公开争辩并转人工。"),
    ("dm-rag-boundary", "FAQ", "私信 RAG 回复与人工转接", "仅根据知识库资料生成建议回复，并说明可确认的下一步。价格、付款、退款、投诉、个人信息、联系方式、医疗法律金融、威胁辱骂、无资料依据的问题必须转人工，不自动发送。"),
    ("publish-checklist", "FAQ", "发布前检查清单", "发布前检查：标题不超过20字、正文不超过1000字、封面已授权、标签相关、无敏感承诺、链接和联系方式合规、草稿已人工审核。自动发布前保留内容快照。"),
]


@app.post("/api/knowledge/seed")
async def seed_knowledge() -> dict[str, int]:
    inserted = 0
    with conn() as db:
        for seed_key, domain, title, content in SEED_KNOWLEDGE:
            existing = db.execute("SELECT id FROM knowledge WHERE seed_key=?", (seed_key,)).fetchone()
            if existing: continue
            item_id = str(uuid.uuid4())
            db.execute("INSERT INTO knowledge(id,domain,title,content,created_at,seed_key) VALUES(?,?,?,?,?,?)", (item_id, domain, title, content, now(), seed_key))
            db.execute("INSERT INTO knowledge_fts(title,content,domain,entity_id) VALUES(?,?,?,?)", (title, content, domain, item_id))
            inserted += 1
    return {"inserted": inserted, "total": len(SEED_KNOWLEDGE)}


@app.post("/api/knowledge")
async def add_knowledge(body: KnowledgeRequest) -> dict[str, str]:
    item_id = str(uuid.uuid4())
    with conn() as db:
        db.execute("INSERT INTO knowledge(id,domain,title,content,created_at) VALUES(?,?,?,?,?)", (item_id, body.domain, body.title, body.content, now()))
        db.execute("INSERT INTO knowledge_fts(title,content,domain,entity_id) VALUES(?,?,?,?)", (body.title, body.content, body.domain, item_id))
    return {"id": item_id}


def retrieve(query: str, domain: str | None = None) -> list[dict[str, Any]]:
    terms = " ".join(re.findall(r"[\w\u4e00-\u9fff]+", query)[:8]) or query
    where = " AND domain=?" if domain else ""
    params: tuple[Any, ...] = (terms, domain) if domain else (terms,)
    try:
        found = rows(f"SELECT title,content,domain,entity_id FROM knowledge_fts WHERE knowledge_fts MATCH ?{where} LIMIT 4", params)
        if found:
            return found
    except sqlite3.OperationalError:
        pass
    like = f"%{query[:20]}%"
    if domain:
        return rows("SELECT title,content,domain,id AS entity_id FROM knowledge WHERE domain=? AND (title LIKE ? OR content LIKE ?) LIMIT 4", (domain, like, like))
    return rows("SELECT title,content,domain,id AS entity_id FROM knowledge WHERE title LIKE ? OR content LIKE ? LIMIT 4", (like, like))


def draft_sources(topic: str) -> tuple[list[dict[str, Any]], str]:
    matched = retrieve(topic, "爆款分析") + retrieve(topic)
    sources = list({item["entity_id"]: item for item in matched}.values())[:6]
    if sources:
        return sources, "matched"
    recent = rows("SELECT id AS entity_id,title,content,domain FROM knowledge WHERE source_note_id IS NOT NULL ORDER BY created_at DESC LIMIT 4")
    generic = rows("SELECT id AS entity_id,title,content,domain FROM knowledge WHERE domain='爆款分析' AND source_note_id IS NULL ORDER BY created_at DESC LIMIT 3")
    sources = list({item["entity_id"]: item for item in recent + generic}.values())[:7]
    return sources, "fallback" if sources else "empty"


@app.get("/api/drafts")
async def drafts() -> list[dict[str, Any]]: return rows("SELECT * FROM drafts ORDER BY created_at DESC")


@app.post("/api/drafts/generate")
async def generate_draft(body: DraftRequest) -> dict[str, str]:
    sources, source_mode = draft_sources(body.topic)
    context = "\n".join(f"{s['title']}：{s['content'][:300]}" for s in sources)
    variation = scalar("SELECT count(*) FROM drafts WHERE topic=?", (body.topic,)) + 1
    if not context:
        raise HTTPException(409, "知识库中没有可用资料，请先初始化基础知识库或完成笔记分析")
    prompt = f"""为小红书主题「{body.topic}」生成一份可编辑草稿。必须依据下列资料，不能编造业务事实；第 {variation} 次生成请换一个创作角度。
只返回 JSON 对象：title_candidates（3 个不超过 20 字的字符串）、title（从候选中选择）、content（不超过 1000 字）、tags（数组）、cover_prompt、creative_angle、citations（实际使用的资料标题数组）。
资料：{context}"""
    try:
        item = json_from_model(deepseek(prompt))
    except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(502, f"AI 草稿生成失败：{exc}") from exc
    if not isinstance(item.get("title"), str) or not isinstance(item.get("content"), str) or not isinstance(item.get("tags"), list) or not isinstance(item.get("cover_prompt"), str):
        raise HTTPException(502, "AI 草稿字段不完整，请重试")
    draft_id = str(uuid.uuid4())
    with conn() as db: db.execute("INSERT INTO drafts(id,topic,title,content,tags,cover_prompt,cover_path,sources,source_mode,status,created_at,published_at,snapshot) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (draft_id, body.topic, str(item["title"])[:20], str(item["content"])[:1000], ",".join(item["tags"]), item["cover_prompt"], body.cover_path, json.dumps([s["entity_id"] for s in sources]), source_mode, "draft", now(), None, None))
    return {"id": draft_id}


def draft_transition(draft_id: str, required: str, next_state: str) -> None:
    if not rows("SELECT id FROM drafts WHERE id=? AND status=?", (draft_id, required)): raise HTTPException(409, f"草稿当前状态不允许此操作（必须为 {required}）")
    with conn() as db: db.execute("UPDATE drafts SET status=? WHERE id=?", (next_state, draft_id))

@app.post("/api/drafts/{draft_id}/approve")
async def approve(draft_id: str) -> dict[str, str]: draft_transition(draft_id, "draft", "approved"); return {"status": "approved"}
@app.post("/api/drafts/{draft_id}/reject")
async def reject(draft_id: str) -> dict[str, str]: draft_transition(draft_id, "draft", "rejected"); return {"status": "rejected"}


@app.post("/api/drafts/{draft_id}/generate-cover")
async def generate_cover(draft_id: str) -> dict[str, str]:
    record = rows("SELECT * FROM drafts WHERE id=?", (draft_id,))
    if not record: raise HTTPException(404, "草稿不存在")
    cfg, item = get_settings(True), record[0]
    if not cfg.get("image_base_url") or not cfg.get("image_api_key") or not cfg.get("image_model"):
        raise HTTPException(409, "请先在设置中填写图像 API 地址、密钥和模型名")
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(cfg["image_base_url"].rstrip("/") + "/images/generations", headers={"Authorization": f"Bearer {cfg['image_api_key']}"}, json={"model": cfg["image_model"], "prompt": item["cover_prompt"], "size": "1024x1024", "response_format": "b64_json"})
            response.raise_for_status()
            image = response.json()["data"][0]
            if image.get("b64_json"):
                content = base64.b64decode(image["b64_json"])
            elif image.get("url"):
                content = (await client.get(image["url"])).content
            else: raise RuntimeError("图像服务未返回图片")
        directory = DATA / "covers"; directory.mkdir(exist_ok=True)
        path = directory / f"{draft_id}.png"; path.write_bytes(content)
        with conn() as db: db.execute("UPDATE drafts SET cover_path=? WHERE id=?", (str(path.resolve()), draft_id))
        return {"cover_path": str(path.resolve())}
    except HTTPException: raise
    except Exception as exc: raise HTTPException(502, f"封面生成失败：{exc}")

@app.post("/api/drafts/{draft_id}/publish")
async def publish(draft_id: str) -> dict[str, str]:
    record = rows("SELECT * FROM drafts WHERE id=?", (draft_id,))
    if not record or record[0]["status"] != "approved": raise HTTPException(409, "仅审核通过的草稿可发布")
    item = record[0]
    if not item.get("cover_path"):
        raise HTTPException(409, "请先为草稿导入或生成至少一张封面图片，再发布")
    with conn() as db: db.execute("UPDATE drafts SET status='publishing',snapshot=? WHERE id=?", (json.dumps(item, ensure_ascii=False), draft_id))
    try:
        result = await mcp_call("publish_content", {"title": item["title"], "content": item["content"], "images": [item["cover_path"]], "tags": item["tags"].split(",")})
        with conn() as db: db.execute("UPDATE drafts SET status='published',published_at=?,publish_error=NULL WHERE id=?", (now(), draft_id))
        return {"status": "published", "result": str(result)}
    except Exception as exc:
        with conn() as db: db.execute("UPDATE drafts SET status='failed',publish_error=? WHERE id=?", (str(exc)[:500], draft_id))
        raise HTTPException(502, f"发布失败：{exc}")


@app.get("/api/messages")
async def messages() -> list[dict[str, Any]]: return rows("SELECT * FROM messages ORDER BY created_at DESC")

@app.post("/api/messages")
async def message(body: MessageRequest) -> dict[str, str]:
    citations = retrieve(body.content, "FAQ") + retrieve(body.content, "产品/服务政策") + retrieve(body.content, "品牌资料")
    high = bool(RISK.search(body.content)) or not citations
    risk, status = ("high", "handoff") if high else ("low", "suggested")
    prompt = f"你是客服。仅依照资料给出简洁、友好、无承诺的中文回复。资料：{citations}。用户：{body.content}"
    try:
        suggestion = deepseek(prompt)
    except RuntimeError:
        suggestion = "这类问题需要人工同事进一步处理，我已为你转接。" if high else "感谢你的留言！我们已收到，会尽快为你确认并回复。"
    message_id = str(uuid.uuid4())
    with conn() as db: db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", (message_id, body.sender, body.content, suggestion, json.dumps([x["entity_id"] for x in citations]), risk, status, now()))
    return {"id": message_id, "risk": risk}


@app.get("/api/settings")
async def settings() -> dict[str, str]: return get_settings()
@app.post("/api/settings")
async def save_settings(body: SettingsRequest) -> dict[str, str]:
    existing = get_settings(True)
    with conn() as db:
        for key, value in body.model_dump().items():
            if "api_key" in key and (value == "••••••••" or not value): value = existing.get(key, "")
            if "api_key" in key: value = protect_secret(value)
            db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    return {"status": "saved"}


if STATIC.exists():
    if (STATIC / "assets").exists(): app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")
    @app.get("/visual.js")
    async def visual_script(): return FileResponse(STATIC / "visual.js", media_type="application/javascript")
    @app.get("/{path:path}")
    async def spa(path: str): return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8787)
