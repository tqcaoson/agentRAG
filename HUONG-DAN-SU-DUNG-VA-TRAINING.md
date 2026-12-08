# Hướng dẫn sử dụng và training AgentRAG

Giả định bạn đã cài đặt xong theo [HUONG-DAN-CAI-DAT.md](HUONG-DAN-CAI-DAT.md)
và app đang chạy tại http://localhost:8501.

## 1. Tổng quan giao diện

Sidebar bên trái có 4 trang, chuyển qua lại bằng nút radio:

- **💬 Chat** — hỏi đáp streaming, tạo file/ảnh/Excel, đính kèm tài liệu.
- **📚 Knowledge** — xem, sửa, xóa, upload tài liệu đã train; xem job của worker.
- **🤖 Bots** — cấu hình bot/persona (system prompt, provider, model).
- **📊 Admin** — thống kê usage (token, chi phí, độ trễ) bằng DuckDB.

Sidebar còn có: trạng thái API + Qdrant, ô chọn **bot đang dùng**, nút
**➕ Chat mới** và **lịch sử chat** (lưu trong SQLite, tắt mở lại vẫn còn).

## 2. Chat

### 2.1. Hỏi đáp từ knowledge

Gõ câu hỏi vào ô chat ở cuối trang rồi Enter. Ví dụ:

- "Tóm tắt project cá nhân hiện tại của tôi."
- "Tôi đã học được gì về RAG?"
- "Liệt kê các việc cần làm còn chưa xong."

Hệ thống tìm chunk liên quan trong Qdrant, rerank bằng BM25 + MMR rồi
đưa vào LLM để trả lời **streaming từng token** (chữ hiện dần như
ChatGPT). Dưới câu trả lời có mục **📎 Nguồn tham khảo** liệt kê file +
chunk đã dùng. Nếu knowledge không có thông tin, hệ thống vẫn trả lời
bằng kiến thức chung của model và nói rõ là không dựa trên tài liệu local.

### 2.2. Ngữ cảnh hội thoại và lịch sử chat

Mỗi cuộc trò chuyện được lưu vào SQLite (`storage/agentrag.db`). Bấm vào
1 mục trong **Lịch sử chat** ở sidebar để mở lại, bấm 🗑 để xóa. Trong
cùng 1 cuộc trò chuyện, hệ thống nhớ tối đa 10 lượt gần nhất làm ngữ
cảnh, nên hỏi tiếp kiểu "nói rõ hơn phần rủi ro đi" vẫn hiểu. Bấm
**➕ Chat mới** để bắt đầu cuộc trò chuyện mới (cuộc cũ vẫn còn trong
lịch sử).

Bot được chọn ở sidebar áp dụng cho cuộc trò chuyện mới. Đổi bot giữa
chừng sẽ bắt đầu chat mới với bot đó.

### 2.3. Tạo file, ảnh, Excel

| Muốn làm gì | Gõ ví dụ |
|---|---|
| Tạo file text/markdown | `tạo file story.txt kể một câu chuyện ngắn về robot` |
| Tạo file CSV/JSON/HTML | `tạo file dạng csv gồm danh sách 5 cuốn sách nên đọc` |
| Tạo ảnh PNG | `tạo ảnh robot trong vườn` |
| Tạo Excel | `tạo file plan.xlsx gồm kế hoạch 7 ngày` |

Sau khi tạo xong, app hiện nút **⬇️ Tải file** để tải về (ảnh xem trước
ngay trong chat). File đã tạo cũng được lưu ở `storage/artifacts/` trên
máy host. Ảnh tạo bằng OpenAI Images API nên vẫn cần `OPENAI_API_KEY`
dù chat đang dùng Ollama.

### 2.4. Đính kèm file khi chat

Phía trên ô chat có mục **Đính kèm file vào knowledge**: chọn file
(`.md/.txt/.csv/.pdf/.docx`) rồi gửi câu hỏi, file sẽ được lưu vào
`data/knowledge/uploads/` và train ngay trước khi trả lời. Hữu ích khi
muốn hỏi về 1 tài liệu mới mà không cần qua trang quản lý.

## 3. Training — nạp knowledge mới

Knowledge là các file `.md`, `.txt`, `.csv`, `.pdf`, `.docx` trong
`data/knowledge/`. Có 3 cách thêm:

### Cách 1 — Thả file vào thư mục (worker tự train)

Copy file vào `data/knowledge/` (thư mục có sẵn hoặc thư mục mới tùy ý).
**Worker tự phát hiện và train** trong vòng 30 giây
(`WORKER_SCAN_SECONDS`), không cần bấm gì thêm. Sửa file thì tự train
lại, xóa file thì tự dọn vector. Xem log bằng `docker compose logs worker`.

### Cách 2 — Upload trong UI

Trang **📚 Knowledge** → mục **Upload tài liệu** → chọn thư mục đích,
chọn file → **⬆️ Upload và train**. File trùng tên sẽ ghi đè và train lại.

### Cách 3 — Tạo file text trực tiếp trong UI

Trang **📚 Knowledge** → **✏️ Tạo tài liệu text mới** → nhập thư mục,
tên file (vd `note.md`) và nội dung → **Tạo và train**.

Muốn train lại thủ công: bấm **🔄 Train lại** ở từng file trong trang
Knowledge, **Train lại toàn bộ** (chạy nền qua job queue), hoặc bằng lệnh
`docker compose exec api python src/ingest.py`.

### Training hoạt động thế nào

1. File được cắt thành chunk theo đoạn văn (giữ tiêu đề heading làm ngữ
   cảnh, chồng lấn 180 ký tự ở biên để không mất ý).
2. Mỗi chunk được OpenAI embedding thành vector 1536 chiều.
3. Vector lưu vào Qdrant kèm payload: tên file nguồn, số thứ tự chunk,
   nội dung chunk.
4. Khi hỏi, app tìm chunk giống câu hỏi nhất rồi mới nhờ LLM trả lời.

### Đổi embedding model

Đổi `OPENAI_EMBEDDING_MODEL` (hoặc đổi provider embedding) thì kích thước
vector thay đổi, **bắt buộc** train lại toàn bộ. App tự phát hiện kích
thước khác và xóa collection cũ rồi tạo lại khi bạn chạy ingest.

## 4. Quản lý Knowledge đã train

Mở trang **📚 Knowledge** ở sidebar.

### 4.1. Tổng quan

Đầu trang hiện các chỉ số: trạng thái Qdrant, tổng chunk đã train, số
file trên đĩa, số file đã train, số vector rác, kèm tên collection,
model embedding và kích thước vector đang dùng.

Cuối trang có mục **Jobs gần đây (worker)**: các việc nền worker đã chạy
(train lại toàn bộ, dọn vector rác...) với trạng thái
pending/running/done/failed và kết quả.

### 4.2. Xem tài liệu

Mỗi tài liệu hiện 1 dòng: tên file, trạng thái (✅ đã train /
⚠️ chưa train / ❓ không rõ), số chunk, dung lượng, ngày sửa. Bấm vào
để mở rộng, rồi **👁 Xem nội dung**:

- File `.md/.txt/.csv`: xem và sửa trực tiếp trong ô text.
- File `.pdf/.docx`: xem nội dung text đã trích xuất (chỉ xem). Muốn
  sửa thì upload file mới cùng tên để thay thế.
- Tick **Xem chunks** để xem từng chunk đã train (và xóa từng chunk).
  Đây là cách kiểm tra file đã được cắt/embedding đúng ý chưa.

### 4.3. Sửa tài liệu

Với file text: mở **👁 Xem nội dung** → sửa trong ô text →
**💾 Lưu và train lại**. Hệ thống ghi đè file gốc, xóa vector cũ của
file đó rồi embed lại từ nội dung mới.

Mẹo: sửa file trực tiếp bằng trình soạn thảo bên ngoài (VS Code...)
cũng được — worker tự phát hiện và train lại trong vòng 30 giây.

### 4.4. Xóa tài liệu

Bấm **🗑 Xóa** → xác nhận lần nữa. App xóa cả file gốc trên đĩa và toàn
bộ vector của file đó trong Qdrant. **Không khôi phục được**, nên cân
nhắc trước khi xóa.

Muốn xóa 1 chunk lẻ (không xóa cả file): mở mục chunk của file, bấm 🗑
ở chunk đó. File gốc giữ nguyên; lưu ý nếu train lại file sau này thì
chunk đó sẽ xuất hiện lại (vì nội dung gốc vẫn còn).

### 4.5. Dọn vector rác

Vector rác là chunk của file không còn trên đĩa. Worker tự dọn khi phát
hiện file bị xóa, nên thường không cần can thiệp. Nếu vẫn còn (vd xóa
file lúc hệ thống đang tắt và trạng thái bị lệch), bấm
**🧹 Dọn vector rác** ở mục Thao tác toàn cục.

### 4.6. Train lại toàn bộ

Nút **🔄 Train lại toàn bộ** đẩy 1 job vào hàng đợi, worker xóa sạch
collection rồi embed lại mọi file ở nền (xem tiến độ ở mục Jobs). Dùng khi:

- Đổi embedding model/provider.
- Đổi `RAG_CHUNK_SIZE` / `RAG_CHUNK_OVERLAP`.
- Nghi ngờ index bị lệch sau nhiều lần sửa/xóa.

Việc này tốn phí embedding theo tổng dung lượng knowledge, nên chỉ làm
khi cần; sửa 1 file thì worker tự train lại đúng file đó.

### 4.7. Xóa toàn bộ vector (vùng nguy hiểm)

Nút **🗑 Xóa toàn bộ vector**: xóa sạch collection Qdrant, file gốc giữ
nguyên. Worker sẽ tự train lại mọi file ở lần quét kế tiếp (trong vòng
30 giây), nên đây là cách "làm sạch index" an toàn.

## 5. Bots — nhiều persona, nhiều model

Trang **🤖 Bots** quản lý các bot. Mỗi bot có:

- **System prompt**: persona riêng, vd "Bạn là giáo viên tiếng Nhật,
  giải thích ngắn gọn kèm ví dụ". Persona được ghép với hướng dẫn dùng
  knowledge, không thay thế.
- **Provider / chat model**: để trống = dùng `.env`. Đặt riêng được, vd
  1 bot dùng OpenAI `gpt-4o-mini`, 1 bot dùng Ollama `llama3.2:1b`
  chạy local. (Embedding vẫn dùng chung cấu hình hệ thống để không lệch
  vector trong Qdrant.)
- **Temperature**: độ "sáng tạo" riêng cho bot, hoặc để mặc định.

Bot ⭐ mặc định là bot dùng khi bạn chưa chọn bot nào. Chọn bot ở
sidebar trang Chat trước khi bắt đầu cuộc trò chuyện mới.

## 6. Admin — thống kê usage

Trang **📊 Admin** dùng DuckDB phân tích usage logs: mỗi lượt chat,
embedding, tạo ảnh đều được ghi lại (model, token, độ trễ). Trang này
hiện:

- Tổng lượt chat, tổng token, chi phí ước tính, độ trễ trung bình.
- Biểu đồ token/lượt chat theo ngày; bảng theo model và theo bot.
- Bảng usage gần đây để tra cứu từng lượt gọi.

Chi phí chỉ ước tính cho model có giá trong bảng giá
(`src/analytics.py`); model Ollama local và model chưa có giá sẽ để
trống thay vì đoán. Muốn cập nhật giá, sửa `PRICE_PER_1M_TOKENS` trong
file đó rồi build lại.

## 7. API cho nhà phát triển

Backend FastAPI mở tại http://localhost:8000, tài liệu tương tác ở
http://localhost:8000/docs. Ví dụ gọi chat streaming bằng curl:

```bash
curl -N -X POST http://localhost:8000/api/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"message": "Tôi đang học tới đâu rồi?"}'
```

Các endpoint chính: `/api/chat`, `/api/chat/stream` (SSE),
`/api/conversations`, `/api/bots`, `/api/knowledge/*`,
`/api/admin/usage`, `/api/jobs`, `/api/health`.

## 8. Qdrant Dashboard

Mở http://localhost:6333/dashboard để xem trực tiếp collection
`home_knowledge`: số point, cấu hình vector, và có thể chạy thử search.
Đây là công cụ debug hữu ích khi muốn chắc chắn vector đã vào Qdrant.

## 9. Sao lưu và khôi phục

- **File knowledge:** sao lưu thư mục `data/`. Đây là nguồn sự thật;
  mất Qdrant vẫn train lại được từ đây.
- **SQLite** (`storage/agentrag.db`): chứa bots, lịch sử chat, usage
  logs, jobs. Copy file này là sao lưu xong; khôi phục bằng cách chép
  đè lại (dừng hệ thống trước khi chép).
- **File đã tạo** (ảnh/Excel): nằm ở `storage/artifacts/`.
- **Vector trong Qdrant:** nằm trong Docker volume `qdrant_storage`.
  Không cần sao lưu riêng nếu còn giữ `data/`, vì train lại là có.
- **`.env`:** giữ key OpenAI cẩn thận, đừng đưa lên git.

## 10. Tinh chỉnh RAG (nâng cao)

Sửa các biến trong `.env` rồi `docker compose up -d` để áp dụng:

| Biến | Tăng lên thì... | Giảm xuống thì... |
|---|---|---|
| `RAG_TOP_K` (mặc định 5) | Thêm context, trả lời đầy đủ hơn nhưng tốn token hơn | Trả lời ngắn gọn, tập trung hơn |
| `RAG_CANDIDATE_K` (mặc định 20) | Rerank có nhiều lựa chọn hơn | Rerank nhanh hơn, ít lựa chọn hơn |
| `RAG_MMR_LAMBDA` (mặc định 0.75) | Ưu tiên chunk liên quan nhất | Ưu tiên chunk đa dạng, ít trùng lặp |
| `RAG_CHUNK_SIZE` (mặc định 1200) | Mỗi chunk chứa nhiều ngữ cảnh hơn | Chunk nhỏ, chính xác hơn nhưng dễ mất ngữ cảnh |

Đổi `RAG_CHUNK_SIZE` / `RAG_CHUNK_OVERLAP` xong phải **train lại toàn
bộ** thì chunk mới mới có hiệu lực. Đổi `RAG_TOP_K` / `RAG_CANDIDATE_K` /
`RAG_MMR_LAMBDA` thì chỉ cần restart api, không cần train lại.

## 11. Câu hỏi thường gặp

**Hỏi: Sửa file xong mà chat vẫn trả lời theo nội dung cũ?**

Đáp: Worker quét mỗi 30 giây, đợi hết 1 chu kỳ rồi hỏi lại. Muốn ngay
lập tức thì vào trang Knowledge → bấm **🔄 Train lại** ở file đó. Sửa
bằng nút Lưu trong UI thì đã tự train lại rồi.

**Hỏi: Xóa file ngoài File Explorer rồi mà chat vẫn nhắc tới nó?**

Đáp: Đợi worker quét (30 giây) để tự dọn vector. Vẫn còn thì vào trang
Knowledge → **🧹 Dọn vector rác**.

**Hỏi: Train có tốn phí không?**

Đáp: Có, embedding tính phí theo token qua OpenAI API
(`text-embedding-3-small` rất rẻ, knowledge cá nhân vài MB chỉ tốn vài
nghìn đồng). Chat và tạo ảnh tính phí riêng theo model tương ứng. Xem
tổng chi phí ước tính ở trang 📊 Admin. Dùng Ollama local thì miễn phí.

**Hỏi: Dùng offline hoàn toàn được không?**

Đáp: Được, nếu chuyển `CHAT_PROVIDER` và `EMBEDDING_PROVIDER` sang
`ollama` và chạy Ollama local (xem mục 8 trong hướng dẫn cài đặt). Tạo
ảnh vẫn cần OpenAI.

**Hỏi: Thêm file PDF / Word được không?**

Đáp: Được. Upload trong trang Knowledge, đính kèm khi chat, hoặc thả
file `.pdf`/`.docx` vào `data/knowledge/` cho worker tự train. PDF
dạng scan ảnh (không có lớp text) sẽ không trích xuất được nội dung.
