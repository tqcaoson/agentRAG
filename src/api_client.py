"""Client HTTP gọi FastAPI backend, dùng bởi Streamlit UI.

Streamlit không còn gọi thẳng logic agent/Qdrant nữa mà đi qua REST
API + SSE streaming, đúng kiến trúc frontend/backend tách riêng.
Địa chỉ API lấy từ env API_BASE_URL (mặc định http://localhost:8000;
trong Docker Compose là http://api:8000).
"""

import json
import os

import httpx

API_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000").rstrip("/")

# Chat với model local CPU có thể mất vài phút: read timeout để dài.
_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)


class ApiError(RuntimeError):
    """Lỗi khi gọi API (kèm thông điệp thân thiện để hiện lên UI)."""


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    detail = response.text
    try:
        detail = response.json().get("detail", detail)
    except Exception:
        pass
    raise ApiError(f"API báo lỗi {response.status_code}: {detail}")


def _http_client() -> httpx.Client:
    # trust_env=False: API là service local/nội bộ, không đi qua proxy
    # hệ thống (HTTP_PROXY trên máy có thể làm hỏng gọi localhost).
    return httpx.Client(timeout=_TIMEOUT, trust_env=False)


def _request(method: str, path: str, **kwargs):
    try:
        with _http_client() as client:
            response = client.request(method, f"{API_BASE_URL}{path}", **kwargs)
    except httpx.ConnectError as exc:
        raise ApiError(
            f"Không nối được API tại {API_BASE_URL}. "
            "Kiểm tra container api đã chạy chưa (docker compose ps)."
        ) from exc
    except httpx.HTTPError as exc:
        raise ApiError(f"Lỗi gọi API: {exc}") from exc
    _raise_for_status(response)
    return response.json()


# ----------------------------------------------------------------------
# Health / bots / conversations
# ----------------------------------------------------------------------

def health() -> dict:
    return _request("GET", "/api/health")


def list_bots() -> list[dict]:
    return _request("GET", "/api/bots")["bots"]


def create_bot(name, system_prompt="", provider=None, chat_model=None,
               temperature=None) -> dict:
    return _request("POST", "/api/bots", json={
        "name": name,
        "system_prompt": system_prompt,
        "provider": provider,
        "chat_model": chat_model,
        "temperature": temperature,
    })


def update_bot(bot_id: int, **fields) -> dict:
    return _request("PUT", f"/api/bots/{bot_id}", json=fields)


def set_default_bot(bot_id: int) -> dict:
    return _request("POST", f"/api/bots/{bot_id}/default")


def delete_bot(bot_id: int) -> dict:
    return _request("DELETE", f"/api/bots/{bot_id}")


def list_conversations(bot_id: int | None = None) -> list[dict]:
    params = {"bot_id": bot_id} if bot_id else {}
    return _request("GET", "/api/conversations", params=params)["conversations"]


def get_conversation(conversation_id: int) -> dict:
    return _request("GET", f"/api/conversations/{conversation_id}")


def delete_conversation(conversation_id: int) -> dict:
    return _request("DELETE", f"/api/conversations/{conversation_id}")


# ----------------------------------------------------------------------
# Chat
# ----------------------------------------------------------------------

def chat(message: str, conversation_id: int | None = None,
         bot_id: int | None = None) -> dict:
    return _request("POST", "/api/chat", json={
        "message": message,
        "conversation_id": conversation_id,
        "bot_id": bot_id,
    })


def chat_stream(message: str, conversation_id: int | None = None,
                bot_id: int | None = None):
    """Generator yield (event, data) từ SSE của POST /api/chat/stream.

    event gồm: status, sources, token, artifact, done, error.
    """
    payload = {
        "message": message,
        "conversation_id": conversation_id,
        "bot_id": bot_id,
    }
    try:
        with _http_client() as client, client.stream(
            "POST",
            f"{API_BASE_URL}/api/chat/stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as response:
            if not response.is_success:
                response.read()
                _raise_for_status(response)
            event_name = "message"
            data_lines: list[str] = []
            for line in response.iter_lines():
                if line == "":
                    if data_lines:
                        raw = "\n".join(data_lines)
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            data = {"raw": raw}
                        yield event_name, data
                    event_name = "message"
                    data_lines = []
                elif line.startswith("event:"):
                    event_name = line[len("event:"):].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[len("data:"):].lstrip())
    except httpx.ConnectError as exc:
        raise ApiError(
            f"Không nối được API tại {API_BASE_URL}. "
            "Kiểm tra container api đã chạy chưa (docker compose ps)."
        ) from exc
    except httpx.HTTPError as exc:
        raise ApiError(f"Lỗi gọi API: {exc}") from exc


def download_artifact(download_url: str) -> bytes:
    """Tải bytes của artifact (ảnh/Excel/file) từ API."""
    url = download_url
    if url.startswith("/"):
        url = f"{API_BASE_URL}{url}"
    try:
        with _http_client() as client:
            response = client.get(url, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise ApiError(f"Lỗi tải file: {exc}") from exc
    _raise_for_status(response)
    return response.content


# ----------------------------------------------------------------------
# Knowledge
# ----------------------------------------------------------------------

def knowledge_stats() -> dict:
    return _request("GET", "/api/knowledge/stats")


def knowledge_documents() -> list[dict]:
    return _request("GET", "/api/knowledge/documents")["documents"]


def knowledge_content(source: str) -> dict:
    return _request(
        "GET", "/api/knowledge/documents/content", params={"source": source}
    )


def knowledge_save(source: str, content: str) -> dict:
    return _request(
        "PUT", "/api/knowledge/documents",
        json={"source": source, "content": content},
    )


def knowledge_create(folder: str, filename: str, content: str) -> dict:
    return _request("POST", "/api/knowledge/documents", json={
        "folder": folder, "filename": filename, "content": content,
    })


def knowledge_upload(filename: str, data: bytes, folder: str = "uploads") -> dict:
    return _request(
        "POST", "/api/knowledge/upload",
        files={"file": (filename, data)},
        data={"folder": folder},
    )


def knowledge_delete(source: str) -> dict:
    return _request(
        "DELETE", "/api/knowledge/documents", params={"source": source}
    )


def knowledge_reingest(source: str | None = None) -> dict:
    return _request(
        "POST", "/api/knowledge/reingest", json={"source": source}
    )


def knowledge_chunks(source: str) -> list[dict]:
    return _request(
        "GET", "/api/knowledge/chunks", params={"source": source}
    )["chunks"]


def knowledge_delete_chunk(point_id: str) -> dict:
    return _request("DELETE", f"/api/knowledge/chunks/{point_id}")


def knowledge_orphans() -> list[dict]:
    return _request("GET", "/api/knowledge/orphans")["orphans"]


def knowledge_delete_orphans() -> dict:
    return _request("DELETE", "/api/knowledge/orphans")


def knowledge_wipe_vectors() -> dict:
    return _request("DELETE", "/api/knowledge/vectors")


# ----------------------------------------------------------------------
# Jobs + admin
# ----------------------------------------------------------------------

def list_jobs(limit: int = 20) -> list[dict]:
    return _request("GET", "/api/jobs", params={"limit": limit})["jobs"]


def get_job(job_id: int) -> dict:
    return _request("GET", f"/api/jobs/{job_id}")


def admin_usage(days: int = 30) -> dict:
    return _request("GET", "/api/admin/usage", params={"days": days})


def admin_recent_usage(limit: int = 50) -> list[dict]:
    return _request(
        "GET", "/api/admin/usage/recent", params={"limit": limit}
    )["usage"]
