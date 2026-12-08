"""Worker nền: tự đồng bộ knowledge vào Qdrant + xử lý job queue.

Đây là bản local thay cho DynamoDB Stream + EventBridge Pipes +
Step Functions trong kiến trúc AWS tham khảo:

1. **Theo dõi thư mục knowledge** (quét định kỳ theo hash nội dung,
   không dùng inotify vì bind mount Windows/WSL2 không truyền sự kiện
   đáng tin cậy): file mới/sửa -> train vào Qdrant; file bị xóa ->
   xóa vector tương ứng. Chỉ cần thả file PDF/DOCX/MD vào
   ``data/knowledge/`` là hệ thống tự học.
2. **Job queue** trong SQLite: API đẩy việc nặng (train lại toàn bộ,
   dọn vector rác) vào hàng đợi, worker lấy ra chạy và ghi kết quả.
3. **Dọn vector rác** định kỳ: source còn trong Qdrant nhưng file gốc
   đã biến mất.

Cấu hình qua .env: WORKER_SCAN_SECONDS (mặc định 30),
WORKER_POLL_SECONDS (mặc định 5). Chạy: ``python -m src.worker``.
"""

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

try:
    from . import db, knowledge
    from .ingest import (
        BASE_DIR,
        DATA_DIR,
        build_index,
        content_hash,
        ingest_file,
        iter_files,
    )
    from .qdrant_store import count_points, delete_by_source, list_indexed_sources
    from .request_context import start_usage_collection
except ImportError:  # pragma: no cover - fallback for direct script execution
    import db
    import knowledge
    from ingest import (
        BASE_DIR,
        DATA_DIR,
        build_index,
        content_hash,
        ingest_file,
        iter_files,
    )
    from qdrant_store import count_points, delete_by_source, list_indexed_sources
    from request_context import start_usage_collection

SCAN_SECONDS = int(os.getenv("WORKER_SCAN_SECONDS", "30"))
POLL_SECONDS = int(os.getenv("WORKER_POLL_SECONDS", "5"))
ORPHAN_SWEEP_EVERY_SCANS = 10


def _log(message: str) -> None:
    print(f"[worker] {message}", flush=True)


def _relative_source(path: Path) -> str:
    return str(path.relative_to(BASE_DIR)).replace(os.sep, "/")


def _ingest_and_record(path: Path, source: str, file_hash: str) -> dict:
    """Train 1 file, ghi trạng thái + usage embedding vào SQLite."""
    usage_records = start_usage_collection()
    result = ingest_file(path)
    db.set_indexed_file(source, file_hash, result["chunks"])
    db.log_usage(usage_records)
    return result


def scan_once(first_run: bool = False) -> dict:
    """Quét thư mục knowledge 1 lần và đồng bộ vào Qdrant.

    Trả về thống kê {ingested, seeded, deleted, unchanged}.
    """
    files: dict[str, tuple[Path, str]] = {}
    if DATA_DIR.exists():
        for path in iter_files(DATA_DIR):
            files[_relative_source(path)] = (path, content_hash(path))

    indexed = db.get_indexed_files()

    # Vector đã bị xóa sạch (vd bấm "xóa toàn bộ vector" hoặc Qdrant bị
    # reset) mà bảng trạng thái vẫn ghi đã train -> quên trạng thái để
    # train lại hết, thay vì tưởng là đã có dữ liệu.
    if indexed and count_points() == 0:
        _log("Qdrant đang trống nhưng trạng thái ghi đã train: train lại toàn bộ.")
        db.clear_indexed_files()
        indexed = {}

    # Lần chạy đầu tiên (chưa có trạng thái) mà Qdrant đã có chunk của
    # file (entrypoint đã train lúc khởi động): ghi nhận hash luôn,
    # không train lại thừa tốn phí embedding.
    qdrant_sources: dict[str, int] = {}
    if first_run and not indexed:
        try:
            qdrant_sources = list_indexed_sources()
        except Exception:
            qdrant_sources = {}

    stats = {"ingested": 0, "seeded": 0, "deleted": 0, "unchanged": 0}
    for source, (path, file_hash) in files.items():
        known = indexed.get(source)
        if known and known["content_hash"] == file_hash:
            stats["unchanged"] += 1
            continue
        if qdrant_sources.get(source, 0) > 0:
            db.set_indexed_file(source, file_hash, qdrant_sources[source])
            stats["seeded"] += 1
            continue
        try:
            result = _ingest_and_record(path, source, file_hash)
            stats["ingested"] += 1
            _log(f"Đã train {source} ({result['chunks']} chunks).")
        except Exception as exc:
            _log(f"Lỗi train {source}: {exc}")

    for source in list(indexed):
        if source not in files:
            try:
                deleted_chunks = delete_by_source(source)
                db.remove_indexed_file(source)
                stats["deleted"] += 1
                _log(f"File {source} đã bị xóa, đã dọn {deleted_chunks} chunks.")
            except Exception as exc:
                _log(f"Lỗi dọn vector của {source}: {exc}")

    return stats


def _refresh_indexed_files() -> int:
    """Sau train lại toàn bộ: ghi lại hash + số chunk của mọi file."""
    qdrant_sources = {}
    try:
        qdrant_sources = list_indexed_sources()
    except Exception:
        pass
    count = 0
    if DATA_DIR.exists():
        for path in iter_files(DATA_DIR):
            source = _relative_source(path)
            db.set_indexed_file(
                source, content_hash(path), qdrant_sources.get(source, 0)
            )
            count += 1
    return count


def run_job(job: dict) -> dict:
    """Chạy 1 job. Raise exception nếu thất bại (worker ghi vào DB)."""
    job_type = job["type"]
    payload = job.get("payload") or {}

    if job_type == "reingest_all":
        usage_records = start_usage_collection()
        result = build_index(force=True)
        db.log_usage(usage_records)
        files = _refresh_indexed_files()
        return {"chunks": result.get("chunks"), "files": files}

    if job_type == "ingest_file":
        source = payload.get("source", "")
        path = knowledge.resolve_source(source)
        if not path.exists():
            raise FileNotFoundError(f"Không tìm thấy file: {source}")
        result = _ingest_and_record(path, source, content_hash(path))
        return {"source": source, "chunks": result["chunks"]}

    if job_type == "cleanup_orphans":
        return knowledge.delete_orphans()

    raise ValueError(f"Loại job không hỗ trợ: {job_type}")


def process_pending_jobs() -> int:
    """Chạy hết job đang pending. Trả về số job đã xử lý."""
    processed = 0
    while True:
        job = db.claim_next_job()
        if job is None:
            return processed
        processed += 1
        _log(f"Chạy job #{job['id']} ({job['type']})...")
        try:
            result = run_job(job)
            db.finish_job(job["id"], result)
            _log(f"Job #{job['id']} xong: {result}")
        except Exception as exc:
            db.fail_job(job["id"], str(exc))
            _log(f"Job #{job['id']} lỗi: {exc}")


def main() -> None:
    db.init_db()
    reset = db.reset_running_jobs()
    if reset:
        _log(f"Đưa {reset} job đang chạy dở về hàng đợi.")
    _log(
        f"Worker sẵn sàng. Quét knowledge mỗi {SCAN_SECONDS}s, "
        f"kiểm tra job mỗi {POLL_SECONDS}s."
    )

    first_run = True
    scan_count = 0
    last_scan = 0.0
    while True:
        try:
            process_pending_jobs()
        except Exception as exc:
            _log(f"Lỗi xử lý job: {exc}")

        now = time.monotonic()
        if first_run or now - last_scan >= SCAN_SECONDS:
            try:
                stats = scan_once(first_run=first_run)
                scan_count += 1
                if stats["ingested"] or stats["deleted"] or stats["seeded"]:
                    _log(f"Quét knowledge: {stats}")
                if scan_count % ORPHAN_SWEEP_EVERY_SCANS == 0:
                    orphans = knowledge.delete_orphans()
                    if orphans["deleted_chunks"]:
                        _log(f"Đã dọn vector rác: {orphans}")
            except Exception as exc:
                _log(f"Lỗi quét knowledge: {exc}")
            first_run = False
            last_scan = now

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
