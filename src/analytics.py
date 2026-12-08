"""Analytics usage bằng DuckDB trên bảng usage_logs (SQLite).

Đây là bản local thay cho S3 conversation log + Athena trong kiến trúc
AWS tham khảo: usage được ghi vào SQLite, DuckDB chạy SQL phân tích
(theo ngày / model / bot, token, độ trễ, chi phí ước tính).

Dữ liệu được nạp từ SQLite vào DuckDB in-memory rồi query, thay vì
ATTACH trực tiếp, để không phụ thuộc extension sqlite của DuckDB
(phải tải từ mạng lần đầu). Quy mô cá nhân vài nghìn dòng thì cách
này thừa nhanh.
"""

from datetime import datetime, timedelta, timezone

import duckdb

try:
    from . import db
except ImportError:  # pragma: no cover - fallback for direct script execution
    import db

# Giá tham khảo USD / 1 triệu token (input, output). Model không có
# trong bảng (Ollama chạy local, model mới...) thì chi phí để trống
# thay vì đoán. Sửa bảng này khi giá thay đổi.
PRICE_PER_1M_TOKENS = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "text-embedding-3-small": (0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.0),
}

_COLUMNS = (
    "id", "conversation_id", "message_id", "bot_id", "kind", "provider",
    "model", "prompt_tokens", "completion_tokens", "total_tokens",
    "latency_ms", "status", "created_at",
)


def _load_duckdb(days: int) -> duckdb.DuckDBPyConnection:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db.get_connection() as conn:
        rows = conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM usage_logs"
            " WHERE created_at >= ? ORDER BY id ASC",
            (since,),
        ).fetchall()
    con = duckdb.connect(database=":memory:")
    con.execute(
        """
        CREATE TABLE usage_logs (
            id BIGINT, conversation_id BIGINT, message_id BIGINT,
            bot_id BIGINT, kind VARCHAR, provider VARCHAR, model VARCHAR,
            prompt_tokens BIGINT, completion_tokens BIGINT,
            total_tokens BIGINT, latency_ms BIGINT, status VARCHAR,
            created_at VARCHAR
        )
        """
    )
    if rows:
        con.executemany(
            f"INSERT INTO usage_logs VALUES ({', '.join('?' * len(_COLUMNS))})",
            [tuple(row) for row in rows],
        )
    return con


def _query_dicts(con, sql: str) -> list[dict]:
    cursor = con.execute(sql)
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _estimate_cost(model: str | None, prompt_tokens, completion_tokens):
    price = PRICE_PER_1M_TOKENS.get(model or "")
    if price is None or prompt_tokens is None:
        return None
    input_price, output_price = price
    return round(
        prompt_tokens / 1_000_000 * input_price
        + (completion_tokens or 0) / 1_000_000 * output_price,
        6,
    )


def usage_summary(days: int = 30) -> dict:
    """Tổng hợp usage trong ``days`` ngày gần nhất cho trang admin."""
    con = _load_duckdb(days)
    try:
        totals = _query_dicts(
            con,
            """
            SELECT
                COUNT(*) FILTER (WHERE kind = 'chat') AS chat_calls,
                COUNT(*) FILTER (WHERE kind = 'embedding') AS embedding_calls,
                COUNT(*) FILTER (WHERE kind = 'image') AS image_calls,
                COUNT(*) FILTER (WHERE status = 'error') AS error_calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                ROUND(AVG(latency_ms) FILTER (WHERE kind = 'chat'), 0)
                    AS avg_chat_latency_ms
            FROM usage_logs
            """,
        )[0]

        by_day = _query_dicts(
            con,
            """
            SELECT
                CAST(CAST(created_at AS TIMESTAMP) AS DATE)::VARCHAR AS day,
                COUNT(*) FILTER (WHERE kind = 'chat') AS chat_calls,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM usage_logs
            GROUP BY day
            ORDER BY day ASC
            """,
        )

        by_model = _query_dicts(
            con,
            """
            SELECT
                kind,
                provider,
                model,
                COUNT(*) AS calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                ROUND(AVG(latency_ms), 0) AS avg_latency_ms
            FROM usage_logs
            GROUP BY kind, provider, model
            ORDER BY total_tokens DESC, calls DESC
            """,
        )
        for row in by_model:
            row["estimated_cost_usd"] = _estimate_cost(
                row["model"], row["prompt_tokens"], row["completion_tokens"]
            )

        by_bot = _query_dicts(
            con,
            """
            SELECT
                bot_id,
                COUNT(*) FILTER (WHERE kind = 'chat') AS chat_calls,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM usage_logs
            GROUP BY bot_id
            ORDER BY total_tokens DESC
            """,
        )
    finally:
        con.close()

    bot_names = {bot["id"]: bot["name"] for bot in db.list_bots()}
    for row in by_bot:
        row["bot_name"] = bot_names.get(row["bot_id"], "(hệ thống/worker)")

    known_costs = [
        row["estimated_cost_usd"]
        for row in by_model
        if row["estimated_cost_usd"] is not None
    ]
    totals["estimated_cost_usd"] = round(sum(known_costs), 6) if known_costs else None

    with db.get_connection() as conn:
        conversation_count = conn.execute(
            "SELECT COUNT(*) AS c FROM conversations"
        ).fetchone()["c"]
        message_count = conn.execute(
            "SELECT COUNT(*) AS c FROM messages"
        ).fetchone()["c"]

    return {
        "days": days,
        "totals": totals,
        "by_day": by_day,
        "by_model": by_model,
        "by_bot": by_bot,
        "conversations": conversation_count,
        "messages": message_count,
    }


def recent_usage(limit: int = 50) -> list[dict]:
    """Các dòng usage gần nhất (mới nhất trước) cho bảng chi tiết."""
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM usage_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]
