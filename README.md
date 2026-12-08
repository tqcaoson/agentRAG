# AgentRAG — Personal RAG Assistant (Docker + Qdrant + FastAPI)

Trợ lý RAG cá nhân chạy trên máy của bạn: đọc ghi chú project, ghi chú học
tập, daily note và task cá nhân, rồi trả lời câu hỏi dựa trên chính những
tài liệu đó.

**Cơ chế:** máy local làm harness (chạy toàn bộ hệ thống trong Docker),
LLM dùng **OpenAI API** hoặc **Ollama local** cho chat/embedding/tạo ảnh.
Dữ liệu knowledge vẫn nằm trên máy bạn, dưới dạng file `.md` / `.txt` /
`.csv` / `.pdf` / `.docx` trong `data/knowledge/`.

## Kiến trúc

Hệ thống tách lớp như một sản phẩm thật (tham khảo kiến trúc AWS
Bedrock, thay mọi dịch vụ cloud bằng bản local tương đương):

```
┌──────────────┐   REST + SSE    ┌──────────────┐
│  streamlit   │ ──────────────▶ │     api      │  FastAPI :8000
│  UI :8501    │                 │  REST + SSE  │  /docs xem API
└──────────────┘                 └──────┬───────┘
                                        │
              ┌─────────────────────────┼──────────────────┐
              ▼                         ▼                  ▼
        ┌──────────┐            ┌────────────┐      ┌───────────┐
        │  Qdrant  │            │   SQLite   │      │ OpenAI /  │
        │ (vector) │            │ bots, chat │      │  Ollama   │
        └────▲─────┘            │ usage,jobs │      └───────────┘
             │                  └─────▲──────┘
        ┌────┴───────┐                │
        │   worker   │────────────────┘
        │ watch thư  │  file mới/sửa/xóa trong data/knowledge/
        │ mục + jobs │  là tự train/dọn vector
        └────────────┘
```

| Khối trong kiến trúc AWS tham khảo | Bản local ở đây |
|---|---|
| CloudFront + S3 (React) + WAF | Streamlit UI + Nginx không cần (chạy local) |
| API Gateway + Lambda (FastAPI) | FastAPI backend (`api`, cổng 8000) |
| API Gateway WebSocket (streaming) | SSE streaming từ FastAPI |
| Bedrock Converse API | OpenAI API / Ollama (đổi bằng `.env` hoặc theo từng bot) |
| Bedrock Knowledge Bases + OpenSearch | Qdrant + pipeline ingest (chunk, BM25 + MMR rerank) |
| S3 Documents | Thư mục `data/knowledge/` trên máy host |
| DynamoDB Conversation/Bot Table | SQLite `storage/agentrag.db` |
| DynamoDB Stream + EventBridge + Step Functions | Worker quét thư mục + job queue trong SQLite |
| S3 conversation log + Athena | Usage logs trong SQLite + DuckDB analytics (trang Admin) |

Luồng RAG: chunk theo đoạn văn có giữ heading context + overlap →
embedding → tìm ứng viên theo vector → rerank kết hợp BM25 + MMR →
LLM trả lời **streaming từng token** kèm nguồn trích dẫn.

## Tính năng

- **Chat streaming (SSE)** với lịch sử conversation lưu bền vững trong
  SQLite, chọn bot theo từng cuộc trò chuyện, hiện nguồn tham khảo.
- **Nhiều bot/persona**: mỗi bot có system prompt, provider, model,
  temperature riêng (trang 🤖 Bots). Bot mặc định dùng cấu hình `.env`.
- **Quản lý Knowledge** (trang 📚): xem/sửa/xóa/train lại từng file,
  upload `.md/.txt/.csv/.pdf/.docx`, xem/xóa từng chunk, dọn vector rác.
- **Worker tự động**: thả file vào `data/knowledge/` là tự train; sửa
  file tự train lại; xóa file tự dọn vector. Việc nặng (train lại toàn
  bộ) chạy qua job queue, xem trạng thái trong trang Knowledge.
- **Admin analytics** (trang 📊): DuckDB thống kê token, chi phí ước
  tính, độ trễ theo ngày/model/bot từ usage logs.
- **RESTful API** đầy đủ cho client khác: xem `http://localhost:8000/docs`.
- Tạo ảnh, Excel, file text ngay trong chat như trước.

## Chạy nhanh (Docker — cách khuyên dùng)

Yêu cầu: [Docker Desktop](https://www.docker.com/products/docker-desktop/)
(Windows/Mac) hoặc Docker Engine + Docker Compose (Linux), và 1 OpenAI API key
(hoặc Ollama local, xem mục 8 trong hướng dẫn cài đặt).

```bash
# 1. Vào thư mục project
cd agentRAG-main

# 2. Tạo file cấu hình, điền OPENAI_API_KEY
cp .env.example .env

# 3. Chạy (4 container: streamlit, api, worker, qdrant)
docker compose up -d --build

# 4. Mở trình duyệt
# Giao diện:      http://localhost:8501
# API + tài liệu: http://localhost:8000/docs
# Qdrant:         http://localhost:6333/dashboard
```

Lần đầu chạy, api tự train knowledge trong `data/knowledge/` (nếu Qdrant
đang trống). Xem chi tiết từng bước, kể cả cách kiểm tra và xử lý lỗi,
trong [HUONG-DAN-CAI-DAT.md](HUONG-DAN-CAI-DAT.md). Cách dùng từng trang
trong [HUONG-DAN-SU-DUNG-VA-TRAINING.md](HUONG-DAN-SU-DUNG-VA-TRAINING.md).

Dừng hệ thống: `docker compose down` (dữ liệu Qdrant + SQLite vẫn giữ).
Dừng và xóa cả dữ liệu vector: `docker compose down -v`.

> **Nâng cấp từ bản trước** (chỉ có `app` + `qdrant`): giải nén bản mới
> đè lên thư mục cũ, **giữ lại `.env` và `data/`**, rồi
> `docker compose up -d --build`. Container `app` cũ sẽ được thay bằng
> `api` + `streamlit` + `worker`; lệnh `docker compose exec app ...`
> đổi thành `docker compose exec api ...`. Knowledge đã train trong
> Qdrant giữ nguyên, không phải train lại.

## Chạy không cần Docker (tùy chọn)

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # điền OPENAI_API_KEY
docker run -d --name qdrant -p 6333:6333 qdrant/qdrant:v1.11.3
```

Rồi chạy 3 tiến trình (3 cửa sổ terminal):

```bash
uvicorn src.api:app --port 8000          # backend API
python -m src.worker                     # worker tự đồng bộ knowledge
python -m streamlit run src/app.py       # giao diện (API_BASE_URL mặc định localhost:8000)
```

## Cấu hình (.env)

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `OPENAI_API_KEY` | _(bắt buộc nếu dùng OpenAI)_ | Key OpenAI, lấy tại platform.openai.com/api-keys |
| `AI_PROVIDER` | `openai` | Provider mặc định cho chat + embedding |
| `OPENAI_CHAT_MODEL` | `gpt-4o-mini` | Model trả lời |
| `OPENAI_EMBEDDING_MODEL` | `text-embedding-3-small` | Model embedding (1536 chiều) |
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Địa chỉ Ollama (Docker: dùng `host.docker.internal`) |
| `OLLAMA_CHAT_MODEL` / `OLLAMA_EMBEDDING_MODEL` | `qwen3:4b` / `nomic-embed-text` | Model Ollama |
| `QDRANT_URL` | `http://localhost:6333` | Địa chỉ Qdrant (trong Compose tự dùng `http://qdrant:6333`) |
| `QDRANT_COLLECTION` | `home_knowledge` | Tên collection trong Qdrant |
| `AUTO_INGEST_ON_START` | `true` | Tự train knowledge khi api khởi động mà Qdrant đang trống |
| `API_BASE_URL` | `http://localhost:8000` | Streamlit gọi API ở đâu (Compose tự đặt `http://api:8000`) |
| `SQLITE_PATH` | `storage/agentrag.db` | File SQLite lưu bots/conversations/usage/jobs |
| `WORKER_SCAN_SECONDS` / `WORKER_POLL_SECONDS` | `30` / `5` | Chu kỳ worker quét thư mục / kiểm tra job |
| `RAG_ENABLED` | `true` | `false` = chat trực tiếp, bỏ qua retrieval |
| `RAG_TOP_K` / `RAG_CANDIDATE_K` / `RAG_MMR_LAMBDA` | `5` / `20` / `0.75` | Tham số retrieval + rerank |
| `RAG_CHUNK_SIZE` / `RAG_CHUNK_OVERLAP` | `1200` / `180` | Kích thước chunk và độ chồng lấn (ký tự) |

Đổi provider chat/embedding riêng lẻ bằng `CHAT_PROVIDER` /
`EMBEDDING_PROVIDER` (`openai` hoặc `ollama`), hoặc đặt riêng cho từng
bot trong trang 🤖 Bots.

## API chính

| Endpoint | Ý nghĩa |
|---|---|
| `POST /api/chat` | Chat đồng bộ, trả answer + sources + usage |
| `POST /api/chat/stream` | Chat streaming SSE (`status/sources/token/artifact/done/error`) |
| `GET/POST /api/conversations`, `GET/DELETE /api/conversations/{id}` | Lịch sử chat |
| `GET/POST/PUT/DELETE /api/bots` | Cấu hình bot |
| `GET /api/knowledge/documents`, `POST /api/knowledge/upload` | Quản lý + upload tài liệu (gồm PDF/DOCX) |
| `POST /api/knowledge/reingest` | Train lại 1 file (đồng bộ) hoặc toàn bộ (job nền) |
| `GET /api/admin/usage?days=30` | Analytics DuckDB |
| `GET/POST /api/jobs` | Hàng đợi việc nền của worker |
| `GET /api/health` | Trạng thái hệ thống |

Chi tiết đầy đủ tại `http://localhost:8000/docs` khi hệ thống đang chạy.

## Training (nạp knowledge)

1. Thả file `.md/.txt/.csv/.pdf/.docx` vào `data/knowledge/` — **worker
   tự train** trong vòng `WORKER_SCAN_SECONDS` giây. Sửa/xóa file cũng
   tự đồng bộ.
2. Hoặc upload/tạo/sửa trực tiếp trong trang 📚 Knowledge.
3. Hỏi thử trong khung chat để kiểm tra.

Khi đổi embedding model/provider, **bắt buộc** train lại toàn bộ vì kích
thước vector thay đổi (hệ thống tự phát hiện lệch dimension và train lại,
nhưng chủ động bấm **Train lại toàn bộ** vẫn chắc chắn nhất).

## Cấu trúc thư mục

```
agentRAG-main/
├── docker-compose.yml      # 4 service: streamlit + api + worker + qdrant
├── Dockerfile              # image dùng chung cho api/streamlit/worker
├── docker-entrypoint.sh    # đợi Qdrant, ingest lần đầu (api), chạy service
├── .env.example            # mẫu cấu hình
├── requirements.txt
├── HUONG-DAN-CAI-DAT.md
├── HUONG-DAN-SU-DUNG-VA-TRAINING.md
├── data/knowledge/         # knowledge gốc (.md/.txt/.csv/.pdf/.docx)
├── storage/                # agentrag.db (SQLite) + artifacts/ (ảnh/Excel đã tạo)
└── src/
    ├── api.py              # FastAPI backend: REST + SSE streaming
    ├── app.py              # Streamlit UI (client của API)
    ├── api_client.py       # client HTTP + SSE cho UI
    ├── worker.py           # worker: watch thư mục + job queue
    ├── db.py               # SQLite: bots/conversations/usage/jobs
    ├── analytics.py        # DuckDB analytics trên usage logs
    ├── request_context.py  # thu thập usage + override cấu hình bot
    ├── agent.py            # router chọn tool, run_agent / run_agent_stream
    ├── ingest.py           # đọc file (kể cả PDF/DOCX), chunk, embed, upsert
    ├── qdrant_store.py     # mọi thao tác với Qdrant (tầng duy nhất)
    ├── query.py            # retrieval (vector + BM25 + MMR) + chat/stream
    ├── knowledge.py        # logic quản lý knowledge (sửa/xóa/train lại)
    ├── model_provider.py   # chọn client OpenAI/Ollama
    ├── tools.py            # tóm tắt task, plan, report, tạo file
    └── artifacts.py        # tạo ảnh PNG và workbook XLSX
```
