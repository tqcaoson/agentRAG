"""Ngữ cảnh theo request: thu thập usage + override cấu hình LLM của bot.

API handler đặt ngữ cảnh 1 lần ở đầu request, mọi lời gọi LLM/embedding
bên trong (kể cả trong tools/ingest) đều ghi usage vào cùng một danh
sách, không cần truyền tham số qua từng hàm. Ngoài request (CLI, worker
không đặt ngữ cảnh) thì record_usage là no-op và override rỗng, hệ thống
dùng cấu hình từ .env như cũ.

Lưu ý với SSE streaming: handler phải gọi start_usage_collection() và
set_llm_overrides() TRƯỚC khi tạo StreamingResponse, để ngữ cảnh được
copy vào thread chạy generator. Danh sách usage là object dùng chung
nên các lần append trong thread đều thấy được ở handler.
"""

import contextvars

_usage_records: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "usage_records", default=None
)
_llm_overrides: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "llm_overrides", default=None
)


def start_usage_collection() -> list:
    """Bắt đầu thu thập usage cho request hiện tại. Trả về danh sách sẽ
    được điền dần; handler giữ tham chiếu này để ghi vào DB sau khi xong."""
    records: list = []
    _usage_records.set(records)
    return records


def record_usage(
    kind: str,
    provider: str | None,
    model: str | None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> None:
    """Ghi 1 dòng usage (chat/embedding/image) vào collector của request."""
    records = _usage_records.get()
    if records is None:
        return
    total_tokens = None
    if prompt_tokens is not None or completion_tokens is not None:
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)
    records.append(
        {
            "kind": kind,
            "provider": provider,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
    )


def set_llm_overrides(overrides: dict | None) -> None:
    """Đặt override cấu hình chat của bot cho request hiện tại.

    overrides có thể chứa: provider, chat_model, temperature,
    system_prompt. Giá trị None/thiếu nghĩa là dùng cấu hình .env.
    """
    cleaned = {k: v for k, v in (overrides or {}).items() if v is not None}
    _llm_overrides.set(cleaned or None)


def get_llm_overrides() -> dict:
    return _llm_overrides.get() or {}
