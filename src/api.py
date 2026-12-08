"""FastAPI backend: RESTful API + SSE streaming cho AgentRAG.

Đây là bản local thay cho API Gateway + Lambda trong kiến trúc AWS
tham khảo. Streamlit (và bất kỳ client nào khác) gọi vào đây:

- ``POST /api/chat``: chat đồng bộ, trả đáp án + sources + usage.
- ``POST /api/chat/stream``: chat streaming SSE (status/sources/token/
  artifact/done/error).
- ``/api/conversations``, ``/api/bots``: lịch sử chat + cấu hình bot
  (SQLite, thay DynamoDB).
- ``/api/knowledge/*``: quản lý knowledge (xem/sửa/xóa/upload PDF/DOCX,
  train lại, dọn vector rác).
- ``/api/admin/usage``: analytics DuckDB trên usage logs (thay Athena).
- ``/api/jobs``: hàng đợi việc nền cho worker (thay Step Functions).

Tài liệu API tự sinh ở ``/docs``. Chạy: ``uvicorn src.api:app --port 8000``.
"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(__file__))

try:
    from . import analytics, db, knowledge
    from .agent import run_agent, run_agent_stream
    from .ingest import BASE_DIR, content_hash
    from .model_provider import get_model, get_provider
    from .request_context import set_llm_overrides, start_usage_collection
except ImportError:  # pragma: no cover - fallback for direct script execution
    import analytics
    import db
    import knowledge
    from agent import run_agent, run_agent_stream
    from ingest import BASE_DIR, content_hash
    from model_provider import get_model, get_provider
    from request_context import set_llm_overrides, start_usage_collection

ARTIFACTS_DIR = BASE_DIR / "storage" / "artifacts"

app = FastAPI(
    title="AgentRAG API",
    description="RESTful API + SSE streaming cho hệ thống RAG chạy local.",
    version="2.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

db.init_db()


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _bot_overrides(bot: dict) -> dict:
    return {
        "provider": bot.get("provider"),
        "chat_model": bot.get("chat_model"),
        "temperature": bot.get("temperature"),
    }


def _usage_summary(records: list[dict]) -> dict:
    prompt = sum(r.get("prompt_tokens") or 0 for r in records)
    completion = sum(r.get("completion_tokens") or 0 for r in records)
    return {
        "calls": len(records),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _persist_artifact(artifact) -> dict | None:
    """Lưu file artifact (ảnh/Excel/file text) vào storage/artifacts
    và trả metadata kèm URL tải về."""
    if artifact is None:
        return None
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = Path(artifact.filename).name or "artifact"
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"
    (ARTIFACTS_DIR / stored_name).write_bytes(artifact.data)
    return {
        "filename": artifact.filename,
        "mime_type": artifact.mime_type,
        "preview": artifact.preview,
        "stored_name": stored_name,
        "download_url": f"/api/artifacts/{stored_name}",
    }


def _prepare_chat(message: str, conversation_id: int | None,
                  bot_id: int | None):
    """Xác định bot + conversation, lưu tin nhắn user, lấy history."""
    bot = db.resolve_bot(bot_id)
    if conversation_id is not None:
        conversation = db.get_conversation(conversation_id, with_messages=True)
        if conversation is None:
            raise HTTPException(
                status_code=404,
                detail=f"Không tìm thấy conversation {conversation_id}",
            )
        # Conversation đã gắn bot thì ưu tiên bot đó, trừ khi client
        # chỉ định bot khác rõ ràng.
        if bot_id is None and conversation.get("bot_id"):
            bot = db.resolve_bot(conversation["bot_id"])
    else:
        conversation = db.create_conversation(
            bot_id=bot["id"], title=message.strip()[:60]
        )
        conversation["messages"] = []

    history = [
        {"role": item["role"], "content": item["content"]}
        for item in conversation.get("messages", [])
        if item["role"] in {"user", "assistant"}
    ]
    db.add_message(conversation["id"], "user", message)
    db.touch_conversation(conversation["id"], title=message.strip()[:60])
    return bot, conversation, history


def _finish_chat(conversation: dict, bot: dict, result: dict,
                 usage_records: list[dict], started: float,
                 status: str = "ok") -> tuple[int, dict | None, int]:
    """Lưu tin nhắn assistant + usage, trả (message_id, artifact, latency)."""
    artifact_meta = _persist_artifact(result.get("artifact"))
    message_id = db.add_message(
        conversation["id"],
        "assistant",
        result["answer"],
        sources=result.get("sources") or None,
        artifact=artifact_meta,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    db.log_usage(
        usage_records,
        conversation_id=conversation["id"],
        message_id=message_id,
        bot_id=bot["id"],
        latency_ms=latency_ms,
        status=status,
    )
    db.touch_conversation(conversation["id"])
    return message_id, artifact_meta, latency_ms


def _mark_indexed(source: str, chunks: int) -> None:
    """Ghi nhận file đã train xong để worker không train lại thừa."""
    try:
        path = knowledge.resolve_source(source)
        if path.exists():
            db.set_indexed_file(source, content_hash(path), chunks)
    except Exception:
        pass  # Không ghi được cũng không sao, worker sẽ tự đối chiếu.


def _knowledge_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, FileExistsError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


# ----------------------------------------------------------------------
# Health / root
# ----------------------------------------------------------------------

@app.get("/")
def root():
    return {"name": "AgentRAG API", "version": "2.0.0", "docs": "/docs"}


@app.get("/api/health")
def health():
    stats = knowledge.get_stats()
    try:
        provider = get_provider("chat")
        chat_model = get_model("chat", provider)
    except Exception:
        provider, chat_model = None, None
    return {
        "status": "ok",
        "qdrant_ok": stats["qdrant_ok"],
        "qdrant_message": stats["qdrant_message"],
        "collection": stats["collection"],
        "points_count": stats["points_count"],
        "docs_on_disk": stats["docs_on_disk"],
        "docs_indexed": stats["docs_indexed"],
        "embedding_model": stats["embedding_model"],
        "chat_provider": provider,
        "chat_model": chat_model,
    }


# ----------------------------------------------------------------------
# Chat
# ----------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    conversation_id: int | None = None
    bot_id: int | None = None


@app.post("/api/chat")
def chat(request: ChatRequest):
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message không được để trống")
    bot, conversation, history = _prepare_chat(
        message, request.conversation_id, request.bot_id
    )
    usage_records = start_usage_collection()
    set_llm_overrides(_bot_overrides(bot))
    started = time.monotonic()
    error = None
    try:
        result = run_agent(message, history, bot=bot)
    except Exception as exc:  # Giữ hành vi cũ: lỗi hiện như tin nhắn assistant.
        error = str(exc)
        result = {"kind": "error", "answer": f"Error: {exc}",
                  "sources": [], "artifact": None}
    message_id, artifact_meta, latency_ms = _finish_chat(
        conversation, bot, result, usage_records, started,
        status="error" if error else "ok",
    )
    return {
        "conversation_id": conversation["id"],
        "message_id": message_id,
        "bot_id": bot["id"],
        "kind": result["kind"],
        "answer": result["answer"],
        "sources": result["sources"],
        "artifact": artifact_meta,
        "usage": _usage_summary(usage_records),
        "latency_ms": latency_ms,
        "error": error,
    }


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest):
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message không được để trống")
    bot, conversation, history = _prepare_chat(
        message, request.conversation_id, request.bot_id
    )
    # Đặt ngữ cảnh TRƯỚC khi tạo StreamingResponse để context được copy
    # vào thread chạy generator (usage collector + override của bot).
    usage_records = start_usage_collection()
    set_llm_overrides(_bot_overrides(bot))

    def event_stream():
        started = time.monotonic()
        result = None
        try:
            for event in run_agent_stream(message, history, bot=bot):
                event_type = event["type"]
                if event_type == "result":
                    result = event["result"]
                elif event_type == "status":
                    yield _sse("status", {
                        "stage": event["stage"],
                        "message": event["message"],
                    })
                elif event_type == "sources":
                    yield _sse("sources", {"sources": event["sources"]})
                elif event_type == "token":
                    yield _sse("token", {"content": event["content"]})
        except Exception as exc:
            error_result = {"kind": "error", "answer": f"Error: {exc}",
                            "sources": [], "artifact": None}
            message_id, _artifact, latency_ms = _finish_chat(
                conversation, bot, error_result, usage_records, started,
                status="error",
            )
            yield _sse("error", {
                "message": str(exc),
                "conversation_id": conversation["id"],
                "message_id": message_id,
                "latency_ms": latency_ms,
            })
            return

        message_id, artifact_meta, latency_ms = _finish_chat(
            conversation, bot, result, usage_records, started
        )
        if artifact_meta:
            yield _sse("artifact", artifact_meta)
        yield _sse("done", {
            "conversation_id": conversation["id"],
            "message_id": message_id,
            "bot_id": bot["id"],
            "kind": result["kind"],
            "answer": result["answer"],
            "sources": result["sources"],
            "artifact": artifact_meta,
            "usage": _usage_summary(usage_records),
            "latency_ms": latency_ms,
        })

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/artifacts/{stored_name}")
def download_artifact(stored_name: str):
    # Chỉ cho phép tên file thuần, chặn path traversal.
    if Path(stored_name).name != stored_name:
        raise HTTPException(status_code=400, detail="Tên file không hợp lệ")
    path = ARTIFACTS_DIR / stored_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy file")
    download_name = stored_name.split("_", 1)[-1]
    return FileResponse(path, filename=download_name)


# ----------------------------------------------------------------------
# Conversations
# ----------------------------------------------------------------------

class ConversationCreate(BaseModel):
    bot_id: int | None = None
    title: str = ""


@app.get("/api/conversations")
def list_conversations(bot_id: int | None = None, limit: int = 100):
    return {"conversations": db.list_conversations(bot_id=bot_id, limit=limit)}


@app.post("/api/conversations", status_code=201)
def create_conversation(request: ConversationCreate):
    bot = db.resolve_bot(request.bot_id)
    return db.create_conversation(bot_id=bot["id"], title=request.title)


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: int):
    conversation = db.get_conversation(conversation_id, with_messages=True)
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy conversation {conversation_id}",
        )
    return conversation


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: int):
    if not db.delete_conversation(conversation_id):
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy conversation {conversation_id}",
        )
    return {"deleted": True, "conversation_id": conversation_id}


# ----------------------------------------------------------------------
# Bots
# ----------------------------------------------------------------------

class BotCreate(BaseModel):
    name: str
    system_prompt: str = ""
    provider: str | None = None
    chat_model: str | None = None
    temperature: float | None = None


class BotUpdate(BaseModel):
    name: str | None = None
    system_prompt: str | None = None
    provider: str | None = None
    chat_model: str | None = None
    temperature: float | None = None


@app.get("/api/bots")
def list_bots():
    return {"bots": db.list_bots()}


@app.post("/api/bots", status_code=201)
def create_bot(request: BotCreate):
    if not request.name.strip():
        raise HTTPException(status_code=400, detail="name không được để trống")
    return db.create_bot(
        name=request.name.strip(),
        system_prompt=request.system_prompt,
        provider=request.provider,
        chat_model=request.chat_model,
        temperature=request.temperature,
    )


@app.get("/api/bots/{bot_id}")
def get_bot(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bot {bot_id}")
    return bot


@app.put("/api/bots/{bot_id}")
def update_bot(bot_id: int, request: BotUpdate):
    fields = request.model_dump(exclude_unset=True)
    bot = db.update_bot(bot_id, **fields)
    if bot is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bot {bot_id}")
    return bot


@app.post("/api/bots/{bot_id}/default")
def set_default_bot(bot_id: int):
    bot = db.set_default_bot(bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bot {bot_id}")
    return bot


@app.delete("/api/bots/{bot_id}")
def delete_bot(bot_id: int):
    if db.get_bot(bot_id) is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bot {bot_id}")
    if not db.delete_bot(bot_id):
        raise HTTPException(
            status_code=400, detail="Không thể xóa bot cuối cùng còn lại"
        )
    return {"deleted": True, "bot_id": bot_id}


# ----------------------------------------------------------------------
# Knowledge
# ----------------------------------------------------------------------

@app.get("/api/knowledge/stats")
def knowledge_stats():
    return knowledge.get_stats()


@app.get("/api/knowledge/documents")
def knowledge_documents():
    return {"documents": knowledge.list_documents()}


@app.get("/api/knowledge/documents/content")
def knowledge_document_content(source: str):
    try:
        content = knowledge.read_document(source)
    except Exception as exc:
        raise _knowledge_error(exc)
    return {
        "source": source,
        "content": content,
        "editable": knowledge.is_editable(source),
    }


class DocumentSave(BaseModel):
    source: str
    content: str


@app.put("/api/knowledge/documents")
def knowledge_document_save(request: DocumentSave):
    usage_records = start_usage_collection()
    try:
        result = knowledge.save_document(request.source, request.content)
    except Exception as exc:
        raise _knowledge_error(exc)
    _mark_indexed(result["source"], result["chunks"])
    db.log_usage(usage_records)
    return result


class DocumentCreate(BaseModel):
    folder: str = "uploads"
    filename: str
    content: str


@app.post("/api/knowledge/documents", status_code=201)
def knowledge_document_create(request: DocumentCreate):
    usage_records = start_usage_collection()
    try:
        result = knowledge.create_document(
            request.folder, request.filename, request.content
        )
    except Exception as exc:
        raise _knowledge_error(exc)
    _mark_indexed(result["source"], result["chunks"])
    db.log_usage(usage_records)
    return result


@app.post("/api/knowledge/upload")
async def knowledge_upload(
    file: UploadFile = File(...),
    folder: str = Form("uploads"),
):
    """Upload file knowledge (md/txt/csv/pdf/docx) và train ngay."""
    data = await file.read()
    usage_records = start_usage_collection()
    try:
        result = knowledge.save_uploaded_file(folder, file.filename or "", data)
    except Exception as exc:
        raise _knowledge_error(exc)
    _mark_indexed(result["source"], result["chunks"])
    db.log_usage(usage_records)
    return result


@app.delete("/api/knowledge/documents")
def knowledge_document_delete(source: str):
    try:
        result = knowledge.delete_document(source)
    except Exception as exc:
        raise _knowledge_error(exc)
    db.remove_indexed_file(source)
    return result


class ReingestRequest(BaseModel):
    source: str | None = None


@app.post("/api/knowledge/reingest")
def knowledge_reingest(request: ReingestRequest):
    """Train lại 1 file (đồng bộ) hoặc toàn bộ (job nền cho worker)."""
    if request.source:
        usage_records = start_usage_collection()
        try:
            result = knowledge.reingest_document(request.source)
        except Exception as exc:
            raise _knowledge_error(exc)
        _mark_indexed(result["source"], result["chunks"])
        db.log_usage(usage_records)
        return {"mode": "sync", **result}
    job_id = db.enqueue_job("reingest_all")
    return {"mode": "job", "job_id": job_id}


@app.get("/api/knowledge/chunks")
def knowledge_chunks(source: str):
    try:
        chunks = knowledge.list_chunks(source)
    except Exception as exc:
        raise _knowledge_error(exc)
    return {"source": source, "chunks": chunks}


@app.delete("/api/knowledge/chunks/{point_id}")
def knowledge_chunk_delete(point_id: str):
    try:
        knowledge.delete_chunk(point_id)
    except Exception as exc:
        raise _knowledge_error(exc)
    return {"deleted": True, "point_id": point_id}


@app.get("/api/knowledge/orphans")
def knowledge_orphans():
    try:
        return {"orphans": knowledge.find_orphans()}
    except Exception as exc:
        raise _knowledge_error(exc)


@app.delete("/api/knowledge/orphans")
def knowledge_orphans_delete():
    try:
        return knowledge.delete_orphans()
    except Exception as exc:
        raise _knowledge_error(exc)


@app.delete("/api/knowledge/vectors")
def knowledge_vectors_delete():
    """Xóa toàn bộ vector. Worker sẽ train lại mọi file ở lần quét sau."""
    try:
        deleted = knowledge.delete_all_vectors()
    except Exception as exc:
        raise _knowledge_error(exc)
    db.clear_indexed_files()
    return {"deleted": deleted}


# ----------------------------------------------------------------------
# Jobs + admin analytics
# ----------------------------------------------------------------------

_JOB_TYPES = {"reingest_all", "ingest_file", "cleanup_orphans"}


class JobCreate(BaseModel):
    type: str
    payload: dict = {}


@app.get("/api/jobs")
def list_jobs(limit: int = 20):
    return {"jobs": db.list_jobs(limit=limit)}


@app.post("/api/jobs", status_code=201)
def create_job(request: JobCreate):
    if request.type not in _JOB_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"type phải là một trong: {', '.join(sorted(_JOB_TYPES))}",
        )
    job_id = db.enqueue_job(request.type, request.payload)
    return db.get_job(job_id)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy job {job_id}")
    return job


@app.get("/api/admin/usage")
def admin_usage(days: int = 30):
    if days < 1 or days > 3650:
        raise HTTPException(status_code=400, detail="days phải từ 1 đến 3650")
    return analytics.usage_summary(days=days)


@app.get("/api/admin/usage/recent")
def admin_usage_recent(limit: int = 50):
    return {"usage": analytics.recent_usage(limit=max(1, min(limit, 500)))}
