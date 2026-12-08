"""SQLite lưu trữ của hệ thống: bot config, conversation, usage, jobs.

Đây là bản local thay cho DynamoDB trong kiến trúc AWS tham khảo:
- ``bots``: cấu hình từng bot/persona (system prompt, provider, model).
- ``conversations`` + ``messages``: lịch sử chat bền vững qua các lần
  khởi động lại (trước đây chỉ nằm trong session Streamlit).
- ``usage_logs``: mỗi lời gọi LLM/embedding/image 1 dòng, để trang
  admin analytics (DuckDB) thống kê token/chi phí/độ trễ.
- ``jobs``: hàng đợi việc nền cho worker (train lại toàn bộ...),
  tương đương EventBridge Pipes + Step Functions ở quy mô local.
- ``indexed_files``: hash nội dung file knowledge đã train, để worker
  phát hiện file mới/sửa/xóa mà không train lại thừa.

File DB mặc định ở ``storage/agentrag.db`` (đổi bằng env SQLITE_PATH).
Bật WAL + busy_timeout để API và worker ghi đồng thời an toàn.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    system_prompt TEXT NOT NULL DEFAULT '',
    provider TEXT,
    chat_model TEXT,
    temperature REAL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER REFERENCES bots(id),
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    sources_json TEXT,
    artifact_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER,
    message_id INTEGER,
    bot_id INTEGER,
    kind TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    latency_ms INTEGER,
    status TEXT NOT NULL DEFAULT 'ok',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_logs(created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    result_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);

CREATE TABLE IF NOT EXISTS indexed_files (
    source TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    chunks INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def db_path() -> Path:
    raw = os.getenv("SQLITE_PATH", "").strip()
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else BASE_DIR / path
    return BASE_DIR / "storage" / "agentrag.db"


def get_connection() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    """Tạo bảng nếu chưa có và seed bot mặc định. Gọi lúc API/worker start."""
    with get_connection() as conn:
        conn.executescript(_SCHEMA)
        count = conn.execute("SELECT COUNT(*) AS c FROM bots").fetchone()["c"]
        if count == 0:
            now = _now()
            conn.execute(
                "INSERT INTO bots (name, system_prompt, is_default, created_at, updated_at)"
                " VALUES (?, '', 1, ?, ?)",
                ("Trợ lý mặc định", now, now),
            )


# ----------------------------------------------------------------------
# Bots
# ----------------------------------------------------------------------

def _bot_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    bot = dict(row)
    bot["is_default"] = bool(bot["is_default"])
    return bot


def list_bots() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM bots ORDER BY is_default DESC, id ASC"
        ).fetchall()
    return [_bot_row(row) for row in rows]


def get_bot(bot_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()
    return _bot_row(row)


def get_default_bot() -> dict:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM bots ORDER BY is_default DESC, id ASC LIMIT 1"
        ).fetchone()
    if row is None:
        init_db()
        return get_default_bot()
    return _bot_row(row)


def resolve_bot(bot_id: int | None) -> dict:
    """Bot theo id, hoặc bot mặc định nếu không chỉ định / id không tồn tại."""
    if bot_id is not None:
        bot = get_bot(bot_id)
        if bot is not None:
            return bot
    return get_default_bot()


def create_bot(name: str, system_prompt: str = "", provider: str | None = None,
               chat_model: str | None = None,
               temperature: float | None = None) -> dict:
    now = _now()
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO bots (name, system_prompt, provider, chat_model,"
            " temperature, is_default, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (name, system_prompt or "", provider or None,
             chat_model or None, temperature, now, now),
        )
        bot_id = cursor.lastrowid
    return get_bot(bot_id)


def update_bot(bot_id: int, **fields) -> dict | None:
    allowed = {"name", "system_prompt", "provider", "chat_model", "temperature"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if get_bot(bot_id) is None:
        return None
    if updates:
        # Chuỗi rỗng cho provider/model nghĩa là quay về cấu hình .env.
        for key in ("provider", "chat_model"):
            if updates.get(key) == "":
                updates[key] = None
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with get_connection() as conn:
            conn.execute(
                f"UPDATE bots SET {assignments}, updated_at = ? WHERE id = ?",
                (*updates.values(), _now(), bot_id),
            )
    return get_bot(bot_id)


def set_default_bot(bot_id: int) -> dict | None:
    if get_bot(bot_id) is None:
        return None
    with get_connection() as conn:
        conn.execute("UPDATE bots SET is_default = 0")
        conn.execute(
            "UPDATE bots SET is_default = 1, updated_at = ? WHERE id = ?",
            (_now(), bot_id),
        )
    return get_bot(bot_id)


def delete_bot(bot_id: int) -> bool:
    """Xóa bot. Không cho xóa bot cuối cùng; xóa bot mặc định thì bot
    đầu tiên còn lại thành mặc định. Conversation của bot đã xóa giữ
    nguyên lịch sử (bot_id thành NULL)."""
    with get_connection() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM bots").fetchone()["c"]
        row = conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()
        if row is None or total <= 1:
            return False
        conn.execute(
            "UPDATE conversations SET bot_id = NULL WHERE bot_id = ?", (bot_id,)
        )
        conn.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
        if row["is_default"]:
            conn.execute(
                "UPDATE bots SET is_default = 1 WHERE id ="
                " (SELECT MIN(id) FROM bots)"
            )
    return True


# ----------------------------------------------------------------------
# Conversations + messages
# ----------------------------------------------------------------------

def create_conversation(bot_id: int | None = None, title: str = "") -> dict:
    now = _now()
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO conversations (bot_id, title, created_at, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (bot_id, title or "", now, now),
        )
        conversation_id = cursor.lastrowid
    return get_conversation(conversation_id, with_messages=False)


def list_conversations(bot_id: int | None = None, limit: int = 100) -> list[dict]:
    query = (
        "SELECT c.*, COUNT(m.id) AS message_count FROM conversations c"
        " LEFT JOIN messages m ON m.conversation_id = c.id"
    )
    params: list = []
    if bot_id is not None:
        query += " WHERE c.bot_id = ?"
        params.append(bot_id)
    query += " GROUP BY c.id ORDER BY c.updated_at DESC LIMIT ?"
    params.append(limit)
    with get_connection() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def get_conversation(conversation_id: int, with_messages: bool = True) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        if row is None:
            return None
        conversation = dict(row)
        if with_messages:
            conversation["messages"] = list_messages(conversation_id, conn=conn)
    return conversation


def delete_conversation(conversation_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
    return cursor.rowcount > 0


def touch_conversation(conversation_id: int, title: str | None = None) -> None:
    with get_connection() as conn:
        if title:
            conn.execute(
                "UPDATE conversations SET updated_at = ?,"
                " title = CASE WHEN title = '' THEN ? ELSE title END"
                " WHERE id = ?",
                (_now(), title, conversation_id),
            )
        else:
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (_now(), conversation_id),
            )


def add_message(conversation_id: int, role: str, content: str,
                sources: list | None = None,
                artifact: dict | None = None) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO messages (conversation_id, role, content,"
            " sources_json, artifact_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                conversation_id,
                role,
                content,
                json.dumps(sources, ensure_ascii=False) if sources else None,
                json.dumps(artifact, ensure_ascii=False) if artifact else None,
                _now(),
            ),
        )
        return cursor.lastrowid


def list_messages(conversation_id: int,
                  conn: sqlite3.Connection | None = None) -> list[dict]:
    own_conn = conn is None
    conn = conn or get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id ASC",
            (conversation_id,),
        ).fetchall()
    finally:
        if own_conn:
            conn.close()
    messages = []
    for row in rows:
        message = dict(row)
        message["sources"] = (
            json.loads(message.pop("sources_json"))
            if message.get("sources_json") else []
        )
        message["artifact"] = (
            json.loads(message.pop("artifact_json"))
            if message.get("artifact_json") else None
        )
        messages.append(message)
    return messages


# ----------------------------------------------------------------------
# Usage logs
# ----------------------------------------------------------------------

def log_usage(records: list[dict], conversation_id: int | None = None,
              message_id: int | None = None, bot_id: int | None = None,
              latency_ms: int | None = None, status: str = "ok") -> int:
    """Ghi các dòng usage thu thập trong 1 request vào DB."""
    if not records:
        return 0
    now = _now()
    rows = [
        (
            conversation_id,
            message_id,
            bot_id,
            record.get("kind", "chat"),
            record.get("provider"),
            record.get("model"),
            record.get("prompt_tokens"),
            record.get("completion_tokens"),
            record.get("total_tokens"),
            latency_ms,
            status,
            now,
        )
        for record in records
    ]
    with get_connection() as conn:
        conn.executemany(
            "INSERT INTO usage_logs (conversation_id, message_id, bot_id,"
            " kind, provider, model, prompt_tokens, completion_tokens,"
            " total_tokens, latency_ms, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)


# ----------------------------------------------------------------------
# Jobs (hàng đợi cho worker)
# ----------------------------------------------------------------------

def enqueue_job(job_type: str, payload: dict | None = None) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO jobs (type, payload_json, status, created_at)"
            " VALUES (?, ?, 'pending', ?)",
            (job_type, json.dumps(payload or {}, ensure_ascii=False), _now()),
        )
        return cursor.lastrowid


def _job_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    job = dict(row)
    job["payload"] = json.loads(job.pop("payload_json") or "{}")
    job["result"] = (
        json.loads(job.pop("result_json")) if job.get("result_json") else None
    )
    return job


def claim_next_job() -> dict | None:
    """Lấy job pending cũ nhất và đánh dấu running (1 worker duy nhất)."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?",
            (_now(), row["id"]),
        )
        job = _job_row(row)
        job["status"] = "running"
        return job


def finish_job(job_id: int, result: dict | None = None) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE jobs SET status = 'done', result_json = ?, error = NULL,"
            " finished_at = ? WHERE id = ?",
            (json.dumps(result or {}, ensure_ascii=False), _now(), job_id),
        )


def fail_job(job_id: int, error: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?"
            " WHERE id = ?",
            (str(error)[:2000], _now(), job_id),
        )


def get_job(job_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_row(row)


def list_jobs(limit: int = 20) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_job_row(row) for row in rows]


def reset_running_jobs() -> int:
    """Job đang running dở dang (worker restart) -> đưa về pending."""
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE jobs SET status = 'pending', started_at = NULL"
            " WHERE status = 'running'"
        )
    return cursor.rowcount


# ----------------------------------------------------------------------
# Indexed files (worker theo dõi thay đổi thư mục knowledge)
# ----------------------------------------------------------------------

def get_indexed_files() -> dict[str, dict]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM indexed_files").fetchall()
    return {row["source"]: dict(row) for row in rows}


def set_indexed_file(source: str, content_hash: str, chunks: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO indexed_files (source, content_hash, chunks, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(source) DO UPDATE SET content_hash = excluded.content_hash,"
            " chunks = excluded.chunks, updated_at = excluded.updated_at",
            (source, content_hash, chunks, _now()),
        )


def remove_indexed_file(source: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM indexed_files WHERE source = ?", (source,))


def clear_indexed_files() -> None:
    """Quên trạng thái đã train (vd sau khi xóa toàn bộ vector), để
    worker train lại mọi file ở lần quét kế tiếp."""
    with get_connection() as conn:
        conn.execute("DELETE FROM indexed_files")
