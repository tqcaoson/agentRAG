import argparse
import csv
import hashlib
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from openai import APIConnectionError

try:
    from .model_provider import (
        connection_error_hint,
        get_client,
        get_model,
        get_provider,
    )
    from .qdrant_store import (
        QDRANT_COLLECTION,
        QDRANT_URL,
        count_points,
        delete_by_source,
        delete_collection,
        ensure_collection,
        get_collection_info,
        get_qdrant_client,
        point_id_for,
        upsert_chunks,
    )
    from .request_context import record_usage
except ImportError:  # pragma: no cover - fallback for direct script execution
    from model_provider import (
        connection_error_hint,
        get_client,
        get_model,
        get_provider,
    )
    from qdrant_store import (
        QDRANT_COLLECTION,
        QDRANT_URL,
        count_points,
        delete_by_source,
        delete_collection,
        ensure_collection,
        get_collection_info,
        get_qdrant_client,
        point_id_for,
        upsert_chunks,
    )
    from request_context import record_usage

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "knowledge"
# Định dạng nạp được vào knowledge. TEXT_EXTENSIONS sửa trực tiếp
# bằng text được; PDF/DOCX chỉ xem nội dung trích xuất, muốn sửa thì
# thay file mới.
SUPPORTED_EXTENSIONS = {".md", ".txt", ".csv", ".pdf", ".docx"}
TEXT_EXTENSIONS = {".md", ".txt", ".csv"}
DEFAULT_CHUNK_SIZE = int(os.getenv("RAG_CHUNK_SIZE", "1200"))
DEFAULT_CHUNK_OVERLAP = int(os.getenv("RAG_CHUNK_OVERLAP", "180"))


def iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS:
            yield path


def content_hash(path: Path) -> str:
    """Hash nội dung file, để worker phát hiện file thay đổi."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _normalize_line(text: str) -> str:
    """Chuẩn hóa dòng để khớp text giữa 2 cách trích xuất PDF."""
    return re.sub(r"\s+", "", text).lower()


def _pdf_heading_sizes(reader) -> dict[str, int]:
    """Nhận diện dòng tiêu đề trong PDF theo cỡ chữ.

    Trả về {dòng đã chuẩn hóa: cấp heading 1-3}. Nội dung vẫn lấy từ
    extract_text() thông thường; hàm này chỉ học xem dòng nào là tiêu
    đề (cỡ chữ lớn hơn chữ thân bài) để gắn breadcrumb khi chunk.
    Mọi lỗi đều trả về {} để quay về cách đọc cũ, không làm hỏng ingest.
    """
    try:
        # Thu thập (dòng, cỡ chữ) từng trang qua visitor của pypdf.
        pages_lines: list[list[tuple[str, float]]] = []
        size_chars: dict[float, int] = {}
        for page in reader.pages:
            fragments: list[tuple[str, float]] = []

            def visitor(text, cm, tm, font_dict, font_size):
                if not text:
                    return
                scale = abs(tm[3]) if tm and len(tm) > 3 else 1.0
                fragments.append((text, round(abs(font_size * scale), 1)))

            page.extract_text(visitor_text=visitor)
            lines: list[tuple[str, float]] = []
            current_text, current_size = "", 0.0
            for text, size in fragments:
                for position, part in enumerate(text.split("\n")):
                    if position > 0:
                        lines.append((current_text, current_size))
                        current_text, current_size = "", 0.0
                    if part:
                        current_text += part
                        current_size = max(current_size, size)
            if current_text:
                lines.append((current_text, current_size))
            cleaned = [(t.strip(), s) for t, s in lines if t.strip()]
            pages_lines.append(cleaned)
            for text, size in cleaned:
                if size > 0:
                    size_chars[size] = size_chars.get(size, 0) + len(text)

        if not size_chars:
            return {}
        # Cỡ chữ thân bài = cỡ chiếm nhiều ký tự nhất.
        body_size = max(size_chars, key=size_chars.get)
        threshold = body_size * 1.15

        candidates: dict[str, float] = {}
        page_counts: dict[str, int] = {}
        for lines in pages_lines:
            seen_on_page = set()
            for text, size in lines:
                if size < threshold or not (2 <= len(text) <= 100):
                    continue
                key = _normalize_line(text)
                if not key:
                    continue
                candidates[key] = max(candidates.get(key, 0.0), size)
                if key not in seen_on_page:
                    page_counts[key] = page_counts.get(key, 0) + 1
                    seen_on_page.add(key)

        # Dòng lặp lại ở hầu hết các trang là header/footer chạy, không
        # phải tiêu đề mục.
        total_pages = max(len(pages_lines), 1)
        candidates = {
            key: size
            for key, size in candidates.items()
            if total_pages < 4 or page_counts.get(key, 0) <= total_pages // 2
        }
        if not candidates:
            return {}

        # Cỡ chữ càng lớn cấp heading càng cao, tối đa 3 cấp.
        tiers = sorted(set(candidates.values()), reverse=True)
        level_of_size = {size: min(index + 1, 3) for index, size in enumerate(tiers)}
        return {key: level_of_size[size] for key, size in candidates.items()}
    except Exception:
        return {}


def _load_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài pypdf nên không đọc được PDF. Cài bằng: pip install pypdf"
        ) from exc
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            # Thử mở bằng mật khẩu rỗng (PDF chỉ khóa chỉnh sửa).
            reader.decrypt("")
        heading_levels = _pdf_heading_sizes(reader)
        pages = []
        for index, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if not text:
                continue
            if heading_levels:
                lines = []
                for line in text.splitlines():
                    level = heading_levels.get(_normalize_line(line))
                    if level and line.strip():
                        lines.append(f"\n{'#' * level} {line.strip()}\n")
                    else:
                        lines.append(line)
                text = "\n".join(lines)
            pages.append(f"[Trang {index}]\n{text}")
    except Exception as exc:
        raise RuntimeError(f"Không đọc được file PDF {path.name}: {exc}") from exc
    return "\n\n".join(pages)


def _docx_heading_level(paragraph) -> int | None:
    """Cấp heading từ style của đoạn văn Word, None nếu không phải."""
    style = paragraph.style
    if style is None:
        return None
    style_id = getattr(style, "style_id", "") or ""
    match = re.match(r"Heading(\d)", style_id)
    if match:
        return min(int(match.group(1)), 6)
    if style_id == "Title":
        return 1
    # Tên style có thể bị bản địa hóa (vd "Tiêu đề 1") tùy máy tạo file.
    match = re.match(r"(?:Heading|Tiêu đề)\s*(\d)", style.name or "")
    if match:
        return min(int(match.group(1)), 6)
    if (style.name or "") == "Title":
        return 1
    return None


def _load_docx_text(path: Path) -> str:
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài python-docx nên không đọc được DOCX. "
            "Cài bằng: pip install python-docx"
        ) from exc
    try:
        document = Document(str(path))
        parts = []
        # Duyệt body theo đúng thứ tự để bảng nằm đúng vị trí, và đoạn
        # văn mang style Heading thành heading markdown cho chunker.
        for child in document.element.body.iterchildren():
            if child.tag == qn("w:p"):
                paragraph = Paragraph(child, document)
                text = paragraph.text.strip()
                if not text:
                    continue
                level = _docx_heading_level(paragraph)
                if level:
                    parts.append(f"{'#' * level} {text}")
                else:
                    parts.append(text)
            elif child.tag == qn("w:tbl"):
                table = Table(child, document)
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
    except Exception as exc:
        raise RuntimeError(f"Không đọc được file DOCX {path.name}: {exc}") from exc
    return "\n\n".join(parts)


def load_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _load_pdf_text(path)
    if suffix == ".docx":
        return _load_docx_text(path)
    if suffix == ".csv":
        with path.open("r", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        lines = []
        for row in rows:
            lines.append(" | ".join(f"{key}: {value}" for key, value in row.items()))
        return "\n".join(lines)

    return path.read_text(encoding="utf-8")


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """Split long text near sentence/word boundaries."""
    pieces: list[str] = []
    remaining = text.strip()
    while len(remaining) > max_chars:
        window = remaining[: max_chars + 1]
        boundaries = [window.rfind(marker) for marker in ("\n", ". ", "! ", "? ", "; ", " ")]
        split_at = max(boundaries)
        if split_at < max_chars // 2:
            split_at = max_chars
        elif window[split_at : split_at + 2] in {". ", "! ", "? ", "; "}:
            split_at += 1
        pieces.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        pieces.append(remaining)
    return pieces


def _overlap_tail(text: str, overlap_chars: int) -> str:
    if overlap_chars <= 0 or not text:
        return ""
    tail = text[-overlap_chars:]
    first_space = tail.find(" ")
    return tail[first_space + 1 :].strip() if first_space >= 0 else tail.strip()


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _parse_sections(text: str) -> list[tuple[str, list[str]]]:
    """Chia văn bản thành các mục theo heading markdown.

    Trả về danh sách (breadcrumb, [đoạn văn]) theo thứ tự xuất hiện,
    breadcrumb dạng "Chương 2 > Ngữ pháp > Thể sai khiến". Heading luôn
    mở mục mới nên chunk không bao giờ trộn nội dung của 2 mục. Mục chỉ
    có heading mà không có nội dung thì không tạo chunk, nhưng vẫn nằm
    trong breadcrumb của các mục con.
    """
    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []  # (cấp, tiêu đề) đang mở
    paragraphs: list[str] = []
    paragraph_lines: list[str] = []
    in_code_fence = False

    def flush_paragraph() -> None:
        if paragraph_lines:
            paragraphs.append("\n".join(paragraph_lines).strip())
            paragraph_lines.clear()

    def flush_section() -> None:
        flush_paragraph()
        if paragraphs:
            breadcrumb = " > ".join(title for _, title in stack)
            sections.append((breadcrumb, list(paragraphs)))
            paragraphs.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
        match = None if in_code_fence else _HEADING_RE.match(stripped)
        if match:
            flush_section()
            level = len(match.group(1))
            title = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
        elif stripped:
            paragraph_lines.append(line.rstrip())
        else:
            flush_paragraph()
    flush_section()
    return sections


def _chunk_section(
    breadcrumb: str,
    paragraphs: list[str],
    max_chars: int,
    overlap_chars: int,
) -> list[str]:
    """Chunk nội dung của 1 mục, gắn breadcrumb lên đầu mỗi chunk.

    Overlap chỉ nối các chunk trong cùng mục; qua mục mới là cắt đứt
    để không trộn chủ đề.
    """
    prefix = breadcrumb.strip()
    budget = max_chars - (len(prefix) + 2 if prefix else 0)
    budget = max(budget, 200)

    bodies: list[str] = []
    current = ""
    for paragraph in paragraphs:
        # Đoạn chắc chắn phải tách nhiều chunk thì chừa chỗ cho overlap,
        # nếu không piece đầy budget sẽ không còn chỗ nối ngữ cảnh.
        piece_cap = budget - overlap_chars if len(paragraph) > budget else budget
        piece_cap = max(piece_cap, 200)
        for piece in _split_long_text(paragraph, piece_cap):
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= budget:
                current = candidate
                continue
            if current:
                bodies.append(current)
            overlap = _overlap_tail(current, overlap_chars)
            available = budget - len(piece) - 2
            if overlap and available > 20:
                overlap = _overlap_tail(overlap, min(overlap_chars, available))
                current = f"{overlap}\n\n{piece}"
            else:
                current = piece
    if current:
        bodies.append(current)

    if not prefix:
        return bodies
    return [f"{prefix}\n\n{body}" for body in bodies]


def chunk_text(
    text: str,
    max_chars: int = DEFAULT_CHUNK_SIZE,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP,
):
    """Chunk theo mục heading: ranh giới tại heading, breadcrumb phân
    cấp gắn đầu chunk, đoạn văn không bị cắt giữa chừng trừ khi quá dài.
    """
    normalized = re.sub(r"\r\n?", "\n", text).strip()
    if not normalized:
        return []

    chunks: list[str] = []
    for breadcrumb, paragraphs in _parse_sections(normalized):
        chunks.extend(
            _chunk_section(breadcrumb, paragraphs, max_chars, overlap_chars)
        )
    return chunks


def chunk_csv_file(path: Path, max_chars: int = DEFAULT_CHUNK_SIZE) -> list[str]:
    """Chunk CSV theo dòng dữ liệu: gộp nguyên dòng tới giới hạn, không
    cắt giữa dòng (trừ dòng đơn lẻ dài hơn giới hạn). Không overlap vì
    mỗi dòng là 1 bản ghi độc lập, overlap sẽ nhân đôi bản ghi.
    """
    with path.open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    lines = [
        " | ".join(f"{key}: {value}" for key, value in row.items())
        for row in rows
    ]

    chunks: list[str] = []
    current = ""
    for line in lines:
        for piece in _split_long_text(line, max_chars):
            candidate = f"{current}\n{piece}" if current else piece
            if len(candidate) <= max_chars:
                current = candidate
                continue
            if current:
                chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def embed_texts(texts: list[str]) -> list[list[float]]:
    provider = get_provider("embedding")
    client = get_client(provider)
    embedding_model = get_model("embedding", provider)
    try:
        response = client.embeddings.create(model=embedding_model, input=texts)
    except APIConnectionError as exc:
        # SDK chỉ báo "Connection error." nên thêm hướng dẫn cụ thể.
        raise RuntimeError(connection_error_hint(provider)) from exc
    usage = getattr(response, "usage", None)
    record_usage(
        "embedding",
        provider,
        embedding_model,
        prompt_tokens=getattr(usage, "prompt_tokens", None) if usage else None,
    )
    return [item.embedding for item in response.data]


def _relative_source(path: Path) -> str:
    return str(path.relative_to(BASE_DIR)).replace(os.sep, "/")


def _prepare_chunks(path: Path) -> tuple[list[str], list[dict]]:
    """Chunk 1 file, trả về (danh sách chunk text, danh sách payload)."""
    source = _relative_source(path)
    if path.suffix.lower() == ".csv":
        chunks = chunk_csv_file(path)
    else:
        chunks = chunk_text(load_text(path))
    documents: list[str] = []
    metadatas: list[dict] = []
    for chunk_index, chunk in enumerate(chunks):
        documents.append(chunk)
        metadatas.append({
            "source": source,
            "chunk_index": chunk_index,
            "content": chunk,
        })
    return documents, metadatas


def _upsert_embedded(documents: list[str], metadatas: list[dict]) -> int:
    """Embed rồi upsert các chunk vào Qdrant. Trả về số chunk đã ghi."""
    if not documents:
        return 0
    # Embed trước, tạo collection sau: nếu API embedding lỗi thì index
    # cũ vẫn nguyên vẹn, không bị xóa rồi bỏ dở giữa chừng.
    embeddings = embed_texts(documents)
    ensure_collection(vector_size=len(embeddings[0]))
    items = [
        {
            "id": point_id_for(
                metadata["source"], metadata["chunk_index"], document
            ),
            "vector": embedding,
            "payload": metadata,
        }
        for document, metadata, embedding in zip(documents, metadatas, embeddings)
    ]
    return upsert_chunks(items)


def build_index(force: bool = False):
    """Index toàn bộ file trong data/knowledge vào Qdrant.

    ``force=True`` xóa sạch collection trước rồi index lại từ đầu (dùng
    khi đổi embedding model hoặc muốn train lại toàn bộ).
    """
    documents: list[str] = []
    metadatas: list[dict] = []

    for path in iter_files(DATA_DIR):
        docs, metas = _prepare_chunks(path)
        documents.extend(docs)
        metadatas.extend(metas)

    if not documents:
        return {"chunks": 0, "collection": QDRANT_COLLECTION, "url": QDRANT_URL}

    if force:
        delete_collection()
    count = _upsert_embedded(documents, metadatas)

    return {"chunks": count, "collection": QDRANT_COLLECTION, "url": QDRANT_URL}


def ingest_file(path: Path) -> dict:
    """Ingest 1 file vào Qdrant.

    Xóa mọi chunk cũ của file này trước rồi mới upsert chunk mới, để
    nội dung đã sửa không để lại vector cũ. Trả về số chunk đã thêm.
    """
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    documents, metadatas = _prepare_chunks(path)
    if not documents:
        # File rỗng: chỉ dọn vector cũ, không thêm gì.
        delete_by_source(_relative_source(path))
        return {"chunks": 0, "collection": QDRANT_COLLECTION}

    # Embed trước, xóa cũ sau: nếu embedding lỗi thì vector cũ còn nguyên.
    embeddings = embed_texts(documents)
    ensure_collection(vector_size=len(embeddings[0]))
    source = _relative_source(path)
    delete_by_source(source)
    items = [
        {
            "id": point_id_for(
                metadata["source"], metadata["chunk_index"], document
            ),
            "vector": embedding,
            "payload": metadata,
        }
        for document, metadata, embedding in zip(documents, metadatas, embeddings)
    ]
    count = upsert_chunks(items)

    return {"chunks": count, "collection": QDRANT_COLLECTION}


def delete_source(source: str) -> dict:
    """Xóa mọi chunk của 1 file nguồn khỏi Qdrant (không xóa file)."""
    deleted = delete_by_source(source)
    return {"deleted_chunks": deleted, "collection": QDRANT_COLLECTION}


def index_is_empty() -> bool:
    """True khi Qdrant chưa có collection hoặc collection chưa có point."""
    try:
        return count_points(client=get_qdrant_client()) == 0
    except Exception:
        return True


def index_matches_embedding_model() -> bool:
    """True khi collection đã có và vector size khớp embedding model hiện tại.

    Dùng 1 lần embed thử ("ping") để biết kích thước vector của model
    đang cấu hình, vì mỗi model có kích thước khác nhau (OpenAI
    text-embedding-3-small = 1536, Ollama nomic-embed-text = 768).
    Nếu không gọi được provider lúc này thì coi như khớp, để app vẫn
    khởi động được; chat sẽ báo lỗi kết nối rõ ràng sau.
    """
    info = get_collection_info()
    if info is None:
        return False
    try:
        probe_dim = len(embed_texts(["ping"])[0])
    except Exception:
        return True
    return info["vector_size"] == probe_dim


def should_skip_ingest(if_empty: bool) -> bool:
    """True khi --if-empty bật và index hiện tại còn dùng được: đã có
    dữ liệu VÀ đúng kích thước vector của embedding model hiện tại.
    Nếu user đổi embedding model (vd OpenAI -> Ollama) thì index cũ
    không tương thích, phải train lại thay vì bỏ qua."""
    if not if_empty or index_is_empty():
        return False
    return index_matches_embedding_model()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Index knowledge files into Qdrant.")
    parser.add_argument(
        "--if-empty",
        action="store_true",
        help="Chỉ index khi collection đang trống (dùng lúc khởi động container).",
    )
    parser.add_argument(
        "--no-force",
        action="store_true",
        help="Không xóa collection trước khi index (mặc định xóa rồi index lại).",
    )
    args = parser.parse_args()

    if should_skip_ingest(args.if_empty):
        print(f"Qdrant collection '{QDRANT_COLLECTION}' đã có dữ liệu, bỏ qua ingest.")
    else:
        if args.if_empty and not index_is_empty():
            print("Kích thước vector đã đổi (đổi embedding model), train lại knowledge...")
        result = build_index(force=not args.no_force)
        print(f"Indexed {result['chunks']} chunks into {result['collection']} at {result['url']}")
