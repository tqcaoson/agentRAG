# Hướng dẫn cài đặt AgentRAG (Docker + Qdrant + FastAPI)

Tài liệu này hướng dẫn cài đặt từ đầu trên máy cá nhân. Máy local chỉ làm
harness (chạy app + Qdrant), LLM dùng OpenAI API nên cần có key OpenAI.

## 1. Chuẩn bị

### 1.1. Docker

- **Windows / macOS:** cài [Docker Desktop](https://www.docker.com/products/docker-desktop/)
  rồi mở Docker Desktop lên và đợi nó báo *Running*.
- **Linux:** cài Docker Engine + Docker Compose plugin theo
  [hướng dẫn chính thức của Docker](https://docs.docker.com/engine/install/).
  Sau khi cài, chạy `docker compose version` để chắc chắn đã có Compose v2.

Kiểm tra Docker đã sẵn sàng:

```bash
docker --version
docker compose version
docker ps
```

`docker ps` chạy được (không báo lỗi kết nối daemon) là đạt.

### 1.2. OpenAI API key

1. Đăng nhập [platform.openai.com](https://platform.openai.com/).
2. Vào **API keys** → **Create new secret key** → copy key (dạng `sk-...`).
3. Tài khoản OpenAI cần có credit/nạp tiền thì API mới gọi được. Key chỉ
   hiện 1 lần lúc tạo, lưu lại cẩn thận.
4. Key chỉ nằm trong file `.env` trên máy bạn, không đưa vào git hay gửi
   cho ai.

### 1.3. Giải nén project

Giải nén file zip ra 1 thư mục, ví dụ:

- Windows: `C:\Users\<bạn>\agentRAG-main`
- macOS/Linux: `~/agentRAG-main`

Mở terminal (Windows: PowerShell hoặc Terminal trong Docker Desktop;
macOS/Linux: Terminal) và vào thư mục đó:

```bash
cd agentRAG-main
```

## 2. Cấu hình

```bash
cp .env.example .env
```

Mở file `.env` bằng trình soạn thảo bất kỳ, sửa dòng:

```env
OPENAI_API_KEY=sk-dien-key-cua-ban-vao-day
```

Các giá trị còn lại để mặc định là chạy được:

- `AI_PROVIDER=openai`
- `OPENAI_CHAT_MODEL=gpt-4o-mini`
- `OPENAI_EMBEDDING_MODEL=text-embedding-3-small`
- `QDRANT_COLLECTION=home_knowledge`
- `QDRANT_URL=http://localhost:6333` — khi chạy bằng Compose, api/worker
  trong container tự dùng `http://qdrant:6333` nên bạn không cần sửa dòng này.

## 3. Chạy lần đầu

```bash
docker compose up -d --build
```

Lệnh này:

1. Build image dùng chung cho api/streamlit/worker (lần đầu mất vài phút
   do tải package Python).
2. Tải image Qdrant `qdrant/qdrant:v1.11.3`.
3. Khởi động 4 container: `agentrag-streamlit` (giao diện :8501),
   `agentrag-api` (FastAPI :8000), `agentrag-worker` (tự đồng bộ
   knowledge) và `agentrag-qdrant` (vector DB :6333).
4. Api đợi Qdrant sẵn sàng rồi tự train knowledge trong
   `data/knowledge/` (vì Qdrant đang trống). Worker quét thư mục mỗi
   30 giây: file mới/sửa/xóa là tự train/dọn vector.

Theo dõi log lần đầu chạy:

```bash
docker compose logs -f api
```

Thấy dòng `Indexed ... chunks into home_knowledge` và
`Application startup complete` là xong.
Bấm `Ctrl+C` để thoát xem log (container vẫn chạy nền).

> **Nâng cấp từ bản cũ** (chỉ có container `app`): giải nén bản mới đè
> lên, giữ lại `.env` và `data/`, chạy `docker compose up -d --build`.
> Knowledge đã train trong Qdrant giữ nguyên. Lệnh
> `docker compose exec app ...` từ nay đổi thành
> `docker compose exec api ...`.

## 4. Kiểm tra

| Kiểm tra | Cách làm | Kết quả đạt |
|---|---|---|
| Container đang chạy | `docker compose ps` | Cả 4 service `running` (api/streamlit `healthy` sau ~40 giây) |
| Giao diện | Mở http://localhost:8501 | Thấy giao diện Home RAG Assistant, sidebar báo "API + Qdrant OK" |
| API | Mở http://localhost:8000/docs | Thấy tài liệu API; `GET /api/health` trả `qdrant_ok: true` |
| Qdrant | Mở http://localhost:6333/dashboard | Thấy collection `home_knowledge` với số point > 0 |
| Chat | Hỏi: "Tóm tắt project cá nhân hiện tại của tôi." | Trả lời streaming từng token, đúng nội dung trong `data/knowledge/00_personal_project/`, kèm nguồn |
| Worker | Thả 1 file `.md` mới vào `data/knowledge/`, đợi ~30 giây | `docker compose logs worker` thấy dòng "Đã train ...", trang Knowledge thấy file đã train |

## 5. Các lệnh vận hành hàng ngày

```bash
docker compose up -d              # khởi động lại sau khi tắt máy
docker compose down               # dừng (giữ nguyên dữ liệu Qdrant + SQLite)
docker compose down -v            # dừng + XÓA dữ liệu Qdrant (train lại từ đầu)
docker compose logs -f api        # xem log backend API
docker compose logs -f worker     # xem log worker tự train knowledge
docker compose logs -f streamlit  # xem log giao diện
docker compose logs -f qdrant     # xem log Qdrant
docker compose restart api        # khởi động lại riêng api
docker compose up -d --build      # build lại sau khi sửa code
docker compose exec api python src/ingest.py   # train lại toàn bộ knowledge
```

## 6. Cập nhật code / cấu hình

- **Sửa code trong `src/`:** chạy `docker compose up -d --build`
  để build lại image. (Code được copy vào image lúc build, không mount
  trực tiếp, nên sửa code xong phải build lại.)
- **Sửa file knowledge trong `data/`:** không cần làm gì thêm. Worker
  quét thư mục mỗi 30 giây và tự train lại file đã sửa (kể cả file
  PDF/DOCX mới thả vào). Muốn train ngay lập tức thì bấm **Train lại**
  trong trang Knowledge.
- **Sửa `.env`:** chạy `docker compose up -d` để container nhận biến mới
  (Compose đọc `.env` lúc tạo container). Đổi embedding model thì nhớ
  train lại toàn bộ.

## 7. Lỗi thường gặp

### `docker: command not found` / `docker compose` báo lỗi

Docker chưa được cài hoặc chưa chạy. Mở Docker Desktop và đợi trạng thái
*Running*, rồi chạy lại lệnh trong terminal mới.

### Container app Restarting, log báo `exec ./docker-entrypoint.sh: no such file or directory`

File `docker-entrypoint.sh` trên máy bạn đã bị chuyển thành line ending
CRLF của Windows (thường do mở/lưu file bằng trình soạn thảo Windows
hoặc qua git với `autocrlf`), làm Linux trong container không tìm thấy
trình thông dịch `/bin/sh`. Dockerfile bản mới đã tự loại bỏ ký tự `\r`
lúc build nên không còn lỗi này: lấy Dockerfile mới, rồi chạy
`docker compose up -d --build app`. Kiểm tra nhanh file trong image cũ
có bị CRLF không:

```bash
docker run --rm --entrypoint sh agentrag-app -c "head -1 /app/docker-entrypoint.sh | od -An -c"
```

Nếu kết quả có `\r` trước `\n` thì đúng là lỗi này.

### App báo `OPENAI_API_KEY is missing`

File `.env` chưa có key thật, hoặc key vẫn là `your_openai_api_key_here`.
Kiểm tra `.env`, sửa key, rồi chạy `docker compose up -d` để tạo lại
container với biến mới.

### App báo `Incorrect API key` / `401`

Key sai hoặc đã bị thu hồi. Tạo key mới trên platform.openai.com, cập nhật
`.env`, rồi `docker compose up -d`.

### App báo `You exceeded your current quota` / `429`

Tài khoản OpenAI hết credit. Nạp thêm credit rồi thử lại. Chat và
embedding đều tính phí theo lượng dùng của OpenAI.

### Chat báo `Error: ... Không kết nối được tới OpenAI API`

Container app không nối được tới `api.openai.com` (lỗi mạng, không phải
sai key — sai key sẽ báo `Incorrect API key`). Kiểm tra từng bước:

```bash
# 1. Xem log app: có dòng "ingest lan dau that bai" không?
docker compose logs api

# 2. Kiểm tra DNS trong container (phải in ra 1 địa chỉ IP)
docker compose exec api python -c "import socket; print(socket.gethostbyname('api.openai.com'))"

# 3. Kiểm tra HTTPS trong container: nếu báo lỗi 401 là TỐT (đã nối
# được, chỉ thiếu key trong request thử); nếu báo URLError/timeout là
# container chưa ra được mạng
docker compose exec api python -c "import urllib.request; urllib.request.urlopen('https://api.openai.com/v1/models', timeout=10)"
```

So sánh với máy host (PowerShell):

```powershell
curl.exe https://api.openai.com/v1/models
```

- Máy host nối được mà container không: khởi động lại Docker Desktop
  (lỗi mạng Docker Desktop sau khi máy sleep/hibernate khá thường gặp),
  kiểm tra tường lửa/VPN.
- Cả hai đều không nối được: mạng của bạn đang chặn `api.openai.com`,
  thử mạng khác hoặc VPN.
- Nối được rồi thì train lại knowledge:
  `docker compose exec api python src/ingest.py`, rồi hỏi lại trong chat.

### Chat báo `400 ... Vector dimension error: expected dim: 1536, got 768`

Collection Qdrant được train bằng embedding model cũ (vd OpenAI 1536
chiều), còn model hiện tại tạo vector khác kích thước (vd Ollama
nomic-embed-text 768 chiều). Bản mới tự phát hiện và train lại khi đổi
model. Với bản cũ, train lại bằng tay 1 lần:

```bash
docker compose exec api python src/ingest.py
```

### Chat báo `400 ... 'temperature' does not support 0.2 with this model`

Một số model mới (vd reasoning model như `gpt-6-luna`) chỉ chấp nhận
`temperature` mặc định (=1). Bản mới tự thử lại không có `temperature`
khi gặp lỗi này, không cần đổi model hay sửa cấu hình.

### `docker ps` thấy Qdrant báo `(unhealthy)` (bản cũ)

Bản compose cũ đặt healthcheck bằng `curl`, mà image Qdrant không có
sẵn `curl` nên check luôn fail dù Qdrant vẫn chạy tốt. Bản mới đã bỏ
healthcheck này (app tự đợi Qdrant trong entrypoint). Cập nhật
`docker-compose.yml` mới rồi chạy `docker compose up -d` để tạo lại
container Qdrant (dữ liệu trong volume giữ nguyên).

### Giao diện báo `Không nối được API tại http://api:8000`

Container `api` chưa chạy hoặc đang lỗi. Kiểm tra:

```bash
docker compose ps            # api có running/healthy không?
docker compose logs api      # xem lỗi khởi động của backend
```

Nguyên nhân thường gặp: `.env` sai định dạng khiến api không start,
hoặc port 8000 bị chiếm. Sửa xong chạy `docker compose up -d`.

### Thả file vào `data/knowledge/` mà chưa thấy train

Worker quét mỗi `WORKER_SCAN_SECONDS` giây (mặc định 30). Đợi hết 1
chu kỳ rồi xem `docker compose logs worker`: phải thấy dòng
`Đã train data/knowledge/...`. Nếu không thấy:

- Kiểm tra worker còn chạy: `docker compose ps`.
- File phải có đuôi `.md/.txt/.csv/.pdf/.docx` và nằm trong
  `data/knowledge/` (kể cả thư mục con).
- PDF bị khóa mật khẩu hoặc file hỏng: log worker sẽ ghi lỗi train
  kèm tên file.

### `docker compose up` báo port `8501` / `8000` / `6333` đã bị chiếm

Đã có chương trình khác dùng port đó. Tìm và tắt chương trình đó, hoặc đổi
port phía host trong `docker-compose.yml`, ví dụ `"8502:8501"`, rồi chạy
lại và mở http://localhost:8502.

### Qdrant không lên / app đợi Qdrant quá 60 giây

Xem log Qdrant: `docker compose logs qdrant`. Thường do máy hết RAM/disk
hoặc volume cũ bị lỗi. Thử `docker compose down -v` rồi `up` lại (lưu ý:
mất toàn bộ vector, phải train lại — file gốc trong `data/` không mất).

### Build image lỗi mạng / timeout khi `pip install`

Mạng yếu hoặc bị chặn tới PyPI. Chạy lại `docker compose up -d --build`.
Nếu vẫn lỗi, kiểm tra proxy/VPN của máy.

### Lỗi kết nối Qdrant dạng `InvalidURL` / `Invalid port` (chỉ khi chạy không Docker)

Máy của bạn đang đặt biến proxy (`HTTP_PROXY` / `NO_PROXY`) mà thư viện
HTTP không đọc được. Thêm `localhost` vào `NO_PROXY`, hoặc tắt proxy cho
lần chạy đó rồi thử lại. Khi chạy bằng Docker Compose thì container
không bị ảnh hưởng vì không kế thừa biến proxy của máy host.

### Chat trả lời nhưng không dùng knowledge của tôi

Qdrant đang trống hoặc collection chưa được train. Vào trang
**Quản lý Knowledge** kiểm tra số vector; nếu bằng 0, bấm
**Train lại toàn bộ**. Cũng kiểm tra `RAG_ENABLED` trong `.env` phải là
`true`.

### Muốn chạy lại từ đầu hoàn toàn sạch

```bash
docker compose down -v
docker compose up -d --build
```

Lệnh này xóa container, volume Qdrant và build lại image. File knowledge
trong `data/` và `.env` không bị ảnh hưởng.

## 8. Dùng Ollama local thay cho OpenAI

App có thể dùng Ollama trên máy host cho chat và/hoặc embeddings, không
tốn phí API. Lưu ý: container Docker không thấy `localhost` của máy host
nên cần 3 bước sau (chỉ làm 1 lần):

### 8.1. Pull model trên máy host

```powershell
ollama list                 # xem model đã có
ollama pull qwen3:4b        # model chat trong .env (OLLAMA_CHAT_MODEL)
ollama pull nomic-embed-text  # model embedding (OLLAMA_EMBEDDING_MODEL)
```

### 8.2. Cho Ollama lắng nghe ngoài localhost

Mặc định Ollama chỉ nghe trên `127.0.0.1` nên container Docker không nối
được. Trên Windows, đặt biến môi trường rồi khởi động lại Ollama:

```powershell
setx OLLAMA_HOST "0.0.0.0:11434"
```

Sau đó thoát hẳn Ollama (icon khay hệ thống > Quit) rồi mở lại. Kiểm tra:

```powershell
curl.exe http://localhost:11434/api/tags
```

Lưu ý: Ollama sẽ nghe trên mọi interface của máy (kể cả mạng LAN). Chỉ
dùng trên mạng nhà đáng tin.

### 8.3. Trỏ app sang Ollama của máy host

Trong `.env`:

```dotenv
AI_PROVIDER=ollama
OLLAMA_BASE_URL=http://host.docker.internal:11434/v1
```

`host.docker.internal` là tên đặc biệt của Docker Desktop (Windows/Mac)
trỏ về máy host. Trên Linux cần thêm vào service `app` trong
`docker-compose.yml`: `extra_hosts: ["host.docker.internal:host-gateway"]`.

Rồi khởi động lại app (không cần build lại vì chỉ đổi biến môi trường):

```bash
docker compose up -d
```

Lần đầu chuyển sang Ollama, collection Qdrant sẽ được tạo lại (vector
embedding của Ollama khác kích thước của OpenAI) và entrypoint tự train
lại knowledge. Xem log để xác nhận: `docker compose logs api`.

### 8.4. Dùng lai: chat OpenAI + embedding Ollama (hoặc ngược lại)

```dotenv
CHAT_PROVIDER=openai
EMBEDDING_PROVIDER=ollama
```

### 8.5. Vẫn báo không kết nối được tới Ollama

Kiểm tra từ trong container (phải trả về 200):

```bash
docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags', timeout=5).status)"
```

- Báo lỗi kết nối: kiểm tra lại bước 8.2 (Ollama đã restart sau khi đặt
  `OLLAMA_HOST` chưa), và Windows Firewall có chặn port 11434 từ mạng
  WSL không.
- Báo 200 mà chat vẫn lỗi: xem log app (`docker compose logs api`), có
  thể model chưa được pull (lỗi `model ... not found`).
