"""Streamlit UI cho AgentRAG — client của FastAPI backend.

UI không gọi thẳng logic agent/Qdrant nữa mà đi qua REST API + SSE
streaming (xem api_client.py). Các trang:
- 💬 Chat: chat streaming, chọn bot, lịch sử conversation lưu ở SQLite.
- 📚 Knowledge: quản lý tài liệu đã train, upload PDF/DOCX/MD/TXT/CSV.
- 🤖 Bots: cấu hình bot/persona (system prompt, provider, model).
- 📊 Admin: analytics usage bằng DuckDB (token, chi phí, độ trễ).
"""

import sys
from pathlib import Path

import streamlit as st

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from src import api_client
except ImportError:
    import api_client

st.set_page_config(page_title="Home RAG Assistant", layout="wide")

st.markdown(
    """
<style>
#MainMenu, footer, header { visibility: hidden; }
.hero {
    padding: 20px; border-radius: 20px;
    border: 1px solid rgba(120,120,120,.2); margin-bottom: 20px;
}
.hero-title { font-size: 28px; font-weight: 700; }
.hero-sub { opacity: .7; }
.card {
    padding: 15px; border-radius: 16px;
    border: 1px solid rgba(120,120,120,.2); margin-bottom: 10px;
}
</style>
""",
    unsafe_allow_html=True,
)

defaults = {
    "page": "💬 Chat",
    "bot_id": None,
    "conversation_id": None,
    "messages": [],
    "artifact_cache": {},
    "notice": None,          # (kind, text) hiển thị 1 lần
    "confirm_delete_source": None,
    "confirm_reingest_all": False,
    "confirm_wipe_vectors": False,
    "confirm_delete_bot": None,
    "composer_upload_nonce": 0,
}
for key, value in defaults.items():
    if key not in st.session_state:
        st.session_state[key] = value


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def notify(kind: str, text: str) -> None:
    st.session_state.notice = (kind, text)


def show_notice() -> None:
    if st.session_state.notice:
        kind, text = st.session_state.notice
        st.session_state.notice = None
        getattr(st, kind)(text)


@st.cache_data(ttl=15, show_spinner=False)
def cached_health() -> dict:
    return api_client.health()


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / 1024 / 1024:.1f} MB"


def artifact_bytes(artifact: dict) -> bytes | None:
    stored_name = artifact.get("stored_name")
    if stored_name in st.session_state.artifact_cache:
        return st.session_state.artifact_cache[stored_name]
    try:
        data = api_client.download_artifact(artifact["download_url"])
    except api_client.ApiError:
        return None
    st.session_state.artifact_cache[stored_name] = data
    return data


def render_artifact(artifact: dict, key_prefix: str) -> None:
    data = artifact_bytes(artifact)
    if data is None:
        st.caption(f"Không tải được file `{artifact.get('filename')}` từ API.")
        return
    if (artifact.get("mime_type") or "").startswith("image/"):
        st.image(data, caption=artifact.get("filename"))
    st.download_button(
        f"⬇️ Tải {artifact.get('filename')}",
        data=data,
        file_name=artifact.get("filename") or "artifact",
        mime=artifact.get("mime_type") or "application/octet-stream",
        key=f"download_{key_prefix}_{artifact.get('stored_name')}",
    )


def render_sources(sources: list) -> None:
    if not sources:
        return
    with st.expander(f"📎 Nguồn tham khảo ({len(sources)})"):
        for item in sources:
            st.markdown(
                f"- `{item.get('source')}` "
                f"(chunk {item.get('chunk_index')}, "
                f"điểm {item.get('score')})"
            )


def load_conversation(conversation_id: int) -> None:
    conversation = api_client.get_conversation(conversation_id)
    st.session_state.conversation_id = conversation["id"]
    if conversation.get("bot_id"):
        st.session_state.bot_id = conversation["bot_id"]
    st.session_state.messages = conversation.get("messages", [])


def start_new_chat() -> None:
    st.session_state.conversation_id = None
    st.session_state.messages = []


# ----------------------------------------------------------------------
# Sidebar
# ----------------------------------------------------------------------

def render_sidebar(bots: list[dict]) -> None:
    with st.sidebar:
        st.markdown(
            """
            <div class="card">
                <h3>Home RAG Assistant</h3>
                <p>FastAPI + Qdrant + SQLite, chạy local.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )

        try:
            health = cached_health()
            if health.get("qdrant_ok"):
                st.success(
                    f"API + Qdrant OK · {health.get('points_count', 0)} chunks · "
                    f"model {health.get('chat_model')}"
                )
            else:
                st.warning(f"Qdrant chưa sẵn sàng: {health.get('qdrant_message')}")
        except api_client.ApiError as exc:
            st.error(str(exc))

        st.session_state.page = st.radio(
            "Trang",
            ["💬 Chat", "📚 Knowledge", "🤖 Bots", "📊 Admin"],
            index=["💬 Chat", "📚 Knowledge", "🤖 Bots", "📊 Admin"].index(
                st.session_state.page
            ),
        )

        st.divider()
        bot_names = {bot["id"]: bot["name"] for bot in bots}
        if st.session_state.bot_id not in bot_names and bots:
            default_bot = next(
                (bot for bot in bots if bot.get("is_default")), bots[0]
            )
            st.session_state.bot_id = default_bot["id"]
        selected_bot = st.selectbox(
            "Bot đang dùng",
            options=list(bot_names),
            format_func=lambda bot_id: bot_names[bot_id],
            index=list(bot_names).index(st.session_state.bot_id)
            if st.session_state.bot_id in bot_names else 0,
        )
        if selected_bot != st.session_state.bot_id:
            st.session_state.bot_id = selected_bot
            start_new_chat()
            st.rerun()

        if st.button("➕ Chat mới", width="stretch"):
            start_new_chat()
            st.rerun()

        st.markdown("**Lịch sử chat**")
        try:
            conversations = api_client.list_conversations()
        except api_client.ApiError as exc:
            st.error(str(exc))
            return
        if not conversations:
            st.caption("Chưa có conversation nào.")
        for conversation in conversations[:30]:
            title = conversation.get("title") or "(không tiêu đề)"
            label = f"{title[:40]} · {conversation.get('message_count', 0)} tin"
            col_open, col_delete = st.columns([5, 1])
            with col_open:
                if st.button(
                    label,
                    key=f"conv_{conversation['id']}",
                    width="stretch",
                    type="primary"
                    if conversation["id"] == st.session_state.conversation_id
                    else "secondary",
                ):
                    try:
                        load_conversation(conversation["id"])
                    except api_client.ApiError as exc:
                        st.error(str(exc))
                    st.rerun()
            with col_delete:
                if st.button("🗑", key=f"conv_del_{conversation['id']}"):
                    try:
                        api_client.delete_conversation(conversation["id"])
                        if conversation["id"] == st.session_state.conversation_id:
                            start_new_chat()
                    except api_client.ApiError as exc:
                        st.error(str(exc))
                    st.rerun()


# ----------------------------------------------------------------------
# Chat page
# ----------------------------------------------------------------------

def render_message(message: dict, index: int) -> None:
    role = message.get("role")
    if role == "system":
        st.info(message.get("content", ""))
        return
    with st.chat_message(role):
        st.markdown(message.get("content", ""))
        if role == "assistant":
            render_sources(message.get("sources") or [])
            if message.get("artifact"):
                render_artifact(message["artifact"], f"msg{index}")


def send_chat_message(user_input: str, uploaded_files) -> None:
    # File đính kèm: upload + train trước, rồi mới hỏi (như hành vi cũ).
    for uploaded in uploaded_files or []:
        try:
            result = api_client.knowledge_upload(
                uploaded.name, uploaded.getvalue(), folder="uploads"
            )
            st.session_state.messages.append({
                "role": "system",
                "content": (
                    f"Đã nạp file `{uploaded.name}` "
                    f"({result['chunks']} chunks) vào knowledge."
                ),
            })
        except api_client.ApiError as exc:
            st.session_state.messages.append({
                "role": "system",
                "content": f"Lỗi nạp file {uploaded.name}: {exc}",
            })
    st.session_state.composer_upload_nonce += 1

    st.session_state.messages.append({"role": "user", "content": user_input})
    with st.chat_message("user"):
        st.markdown(user_input)

    conversation_id = st.session_state.conversation_id
    bot_id = None if conversation_id else st.session_state.bot_id

    answer_parts: list[str] = []
    sources: list = []
    artifact = None
    final_answer = None
    error_text = None

    with st.chat_message("assistant"):
        status_placeholder = st.empty()
        answer_placeholder = st.empty()
        try:
            for event, data in api_client.chat_stream(
                user_input, conversation_id=conversation_id, bot_id=bot_id
            ):
                if event == "status":
                    status_placeholder.caption(f"⏳ {data.get('message', '')}")
                elif event == "sources":
                    sources = data.get("sources", [])
                elif event == "token":
                    answer_parts.append(data.get("content", ""))
                    answer_placeholder.markdown("".join(answer_parts) + " ▌")
                elif event == "artifact":
                    artifact = data
                elif event == "done":
                    final_answer = data.get("answer", "".join(answer_parts))
                    sources = data.get("sources", sources)
                    artifact = data.get("artifact", artifact)
                    st.session_state.conversation_id = data.get("conversation_id")
                elif event == "error":
                    error_text = data.get("message", "Lỗi không rõ")
                    st.session_state.conversation_id = data.get(
                        "conversation_id", st.session_state.conversation_id
                    )
        except api_client.ApiError as exc:
            error_text = str(exc)

        status_placeholder.empty()
        if error_text:
            final_answer = f"Error: {error_text}"
            answer_placeholder.error(final_answer)
        else:
            if final_answer is None:
                final_answer = "".join(answer_parts)
            answer_placeholder.markdown(final_answer)
            render_sources(sources)
            if artifact:
                render_artifact(artifact, "streaming")

    st.session_state.messages.append({
        "role": "assistant",
        "content": final_answer or "",
        "sources": sources,
        "artifact": artifact,
    })
    cached_health.clear()
    st.rerun()


def render_chat_page() -> None:
    st.markdown(
        """
        <div class="hero">
            <div class="hero-title">💬 Chat với knowledge của bạn</div>
            <div class="hero-sub">
                Hỏi đáp dựa trên tài liệu đã train, tạo ảnh/Excel/file,
                lập kế hoạch tuần, báo cáo project.
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    show_notice()

    if not st.session_state.messages:
        st.info(
            "Chưa có tin nhắn nào. Hỏi thử: “Tôi đang học tới đâu rồi?” "
            "hoặc đính kèm file PDF/DOCX/MD để nạp vào knowledge rồi hỏi."
        )
    for index, message in enumerate(st.session_state.messages):
        render_message(message, index)

    upload_key = f"composer_upload_{st.session_state.composer_upload_nonce}"
    uploaded_files = st.file_uploader(
        "Đính kèm file vào knowledge (md/txt/csv/pdf/docx)",
        type=["md", "txt", "csv", "pdf", "docx"],
        accept_multiple_files=True,
        key=upload_key,
    )

    user_input = st.chat_input("Nhập câu hỏi...")
    if user_input and user_input.strip():
        send_chat_message(user_input.strip(), uploaded_files)


# ----------------------------------------------------------------------
# Knowledge page
# ----------------------------------------------------------------------

def render_knowledge_page() -> None:
    st.markdown(
        """
        <div class="hero">
            <div class="hero-title">📚 Quản lý Knowledge</div>
            <div class="hero-sub">
                File trong data/knowledge/ và vector trong Qdrant luôn
                đồng bộ. Thả file vào thư mục là worker tự train.
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    show_notice()

    try:
        stats = api_client.knowledge_stats()
        documents = api_client.knowledge_documents()
    except api_client.ApiError as exc:
        st.error(str(exc))
        return

    cols = st.columns(5)
    cols[0].metric("Qdrant", "OK" if stats["qdrant_ok"] else "Lỗi")
    cols[1].metric("Chunks đã train", stats["points_count"])
    cols[2].metric("File trên đĩa", stats["docs_on_disk"])
    cols[3].metric("File đã train", stats["docs_indexed"])
    cols[4].metric("Vector rác", stats["orphan_chunks"])
    st.caption(
        f"Collection `{stats['collection']}` · embedding model "
        f"`{stats['embedding_model']}` · vector size {stats['vector_size']}"
    )
    if not stats["qdrant_ok"]:
        st.warning(stats["qdrant_message"])

    st.subheader("Upload tài liệu")
    upload_col, folder_col = st.columns([3, 1])
    with folder_col:
        upload_folder = st.text_input("Thư mục", value="uploads", key="upload_folder")
    with upload_col:
        uploads = st.file_uploader(
            "Chọn file (md/txt/csv/pdf/docx)",
            type=["md", "txt", "csv", "pdf", "docx"],
            accept_multiple_files=True,
            key="knowledge_upload",
        )
    if uploads and st.button("⬆️ Upload và train"):
        for uploaded in uploads:
            try:
                result = api_client.knowledge_upload(
                    uploaded.name, uploaded.getvalue(), folder=upload_folder
                )
                action = "Đã ghi đè" if result.get("overwritten") else "Đã nạp"
                notify(
                    "success",
                    f"{action} `{result['source']}` ({result['chunks']} chunks).",
                )
            except api_client.ApiError as exc:
                notify("error", f"Lỗi upload {uploaded.name}: {exc}")
        cached_health.clear()
        st.rerun()

    with st.expander("✏️ Tạo tài liệu text mới"):
        with st.form("create_document"):
            folder = st.text_input("Thư mục", value="uploads")
            filename = st.text_input("Tên file (.md/.txt/.csv)")
            content = st.text_area("Nội dung", height=200)
            if st.form_submit_button("Tạo và train"):
                try:
                    result = api_client.knowledge_create(folder, filename, content)
                    notify(
                        "success",
                        f"Đã tạo `{result['source']}` ({result['chunks']} chunks).",
                    )
                except api_client.ApiError as exc:
                    notify("error", str(exc))
                cached_health.clear()
                st.rerun()

    st.subheader(f"Tài liệu ({len(documents)})")
    status_labels = {
        "indexed": "✅ đã train",
        "not_indexed": "⚠️ chưa train",
        "unknown": "❓ không rõ",
    }
    for index, document in enumerate(documents):
        source = document["source"]
        title = (
            f"{document['name']} · {status_labels.get(document['status'], '')} · "
            f"{document['chunks'] if document['chunks'] is not None else '?'} chunks · "
            f"{format_size(document['size_bytes'])} · {document['modified']}"
        )
        with st.expander(title):
            st.caption(f"`{source}`")
            view_key = f"view_{index}"
            if st.button("👁 Xem nội dung", key=f"btn_{view_key}"):
                st.session_state[view_key] = not st.session_state.get(view_key, False)
            if st.session_state.get(view_key):
                try:
                    detail = api_client.knowledge_content(source)
                except api_client.ApiError as exc:
                    st.error(str(exc))
                    detail = None
                if detail is not None:
                    if detail["editable"]:
                        edited = st.text_area(
                            "Nội dung (sửa rồi lưu để train lại)",
                            value=detail["content"],
                            height=300,
                            key=f"edit_{index}",
                        )
                        if st.button("💾 Lưu và train lại", key=f"save_{index}"):
                            try:
                                result = api_client.knowledge_save(source, edited)
                                notify(
                                    "success",
                                    f"Đã lưu `{source}` ({result['chunks']} chunks).",
                                )
                            except api_client.ApiError as exc:
                                notify("error", str(exc))
                            cached_health.clear()
                            st.rerun()
                    else:
                        st.caption(
                            "File PDF/DOCX chỉ xem nội dung trích xuất. "
                            "Muốn sửa, upload file mới cùng tên để thay thế."
                        )
                        st.text_area(
                            "Nội dung trích xuất",
                            value=detail["content"],
                            height=300,
                            disabled=True,
                            key=f"view_text_{index}",
                        )

            action_cols = st.columns(3)
            with action_cols[0]:
                if st.button("🔄 Train lại", key=f"reingest_{index}"):
                    try:
                        result = api_client.knowledge_reingest(source)
                        notify(
                            "success",
                            f"Đã train lại `{source}` ({result['chunks']} chunks).",
                        )
                    except api_client.ApiError as exc:
                        notify("error", str(exc))
                    cached_health.clear()
                    st.rerun()
            with action_cols[1]:
                show_chunks = st.checkbox("Xem chunks", key=f"chunks_{index}")
            with action_cols[2]:
                if st.session_state.confirm_delete_source == source:
                    if st.button("⚠️ Xác nhận xóa", key=f"del_confirm_{index}"):
                        try:
                            result = api_client.knowledge_delete(source)
                            notify(
                                "success",
                                f"Đã xóa `{source}` và "
                                f"{result['deleted_chunks']} chunks.",
                            )
                        except api_client.ApiError as exc:
                            notify("error", str(exc))
                        st.session_state.confirm_delete_source = None
                        cached_health.clear()
                        st.rerun()
                elif st.button("🗑 Xóa", key=f"del_{index}"):
                    st.session_state.confirm_delete_source = source
                    st.rerun()

            if show_chunks:
                try:
                    chunks = api_client.knowledge_chunks(source)
                except api_client.ApiError as exc:
                    st.error(str(exc))
                    chunks = []
                if not chunks:
                    st.caption("Chưa có chunk nào trong Qdrant.")
                for chunk in chunks:
                    point_id = str(chunk.get("point_id") or "")
                    chunk_cols = st.columns([6, 1])
                    with chunk_cols[0]:
                        st.markdown(
                            f"**Chunk {chunk.get('chunk_index')}** · "
                            f"`{point_id[:8]}...`"
                        )
                        st.text((chunk.get("content") or "")[:500])
                    with chunk_cols[1]:
                        if st.button(
                            "Xóa chunk",
                            key=f"del_chunk_{index}_{point_id}",
                        ):
                            try:
                                api_client.knowledge_delete_chunk(point_id)
                                notify("success", "Đã xóa chunk.")
                            except api_client.ApiError as exc:
                                notify("error", str(exc))
                            cached_health.clear()
                            st.rerun()

    st.divider()
    st.subheader("Thao tác toàn cục")
    global_cols = st.columns(3)
    with global_cols[0]:
        if st.session_state.confirm_reingest_all:
            if st.button("⚠️ Xác nhận train lại toàn bộ"):
                try:
                    result = api_client.knowledge_reingest()
                    notify(
                        "success",
                        f"Đã đẩy job train lại toàn bộ (job #{result['job_id']}). "
                        "Worker sẽ chạy nền, xem trạng thái ở mục Jobs bên dưới.",
                    )
                except api_client.ApiError as exc:
                    notify("error", str(exc))
                st.session_state.confirm_reingest_all = False
                st.rerun()
        elif st.button("🔄 Train lại toàn bộ"):
            st.session_state.confirm_reingest_all = True
            st.rerun()
    with global_cols[1]:
        if st.button("🧹 Dọn vector rác"):
            try:
                result = api_client.knowledge_delete_orphans()
                notify(
                    "success",
                    f"Đã dọn {result['deleted_chunks']} chunks rác "
                    f"từ {result['sources']} source.",
                )
            except api_client.ApiError as exc:
                notify("error", str(exc))
            cached_health.clear()
            st.rerun()
    with global_cols[2]:
        if st.session_state.confirm_wipe_vectors:
            if st.button("⚠️ Xác nhận xóa toàn bộ vector"):
                try:
                    api_client.knowledge_wipe_vectors()
                    notify(
                        "success",
                        "Đã xóa toàn bộ vector. Worker sẽ train lại mọi "
                        "file ở lần quét kế tiếp.",
                    )
                except api_client.ApiError as exc:
                    notify("error", str(exc))
                st.session_state.confirm_wipe_vectors = False
                cached_health.clear()
                st.rerun()
        elif st.button("🗑 Xóa toàn bộ vector"):
            st.session_state.confirm_wipe_vectors = True
            st.rerun()

    st.subheader("Jobs gần đây (worker)")
    try:
        jobs = api_client.list_jobs(limit=10)
    except api_client.ApiError as exc:
        st.error(str(exc))
        jobs = []
    if not jobs:
        st.caption("Chưa có job nào.")
    else:
        st.dataframe(
            [
                {
                    "id": job["id"],
                    "loại": job["type"],
                    "trạng thái": job["status"],
                    "kết quả": str(job.get("result") or job.get("error") or ""),
                    "tạo lúc": job["created_at"],
                }
                for job in jobs
            ],
            width="stretch",
            hide_index=True,
        )


# ----------------------------------------------------------------------
# Bots page
# ----------------------------------------------------------------------

def _bot_form_fields(prefix: str, bot: dict | None = None) -> dict:
    bot = bot or {}
    name = st.text_input("Tên bot", value=bot.get("name", ""), key=f"{prefix}_name")
    system_prompt = st.text_area(
        "System prompt (persona; để trống = mặc định)",
        value=bot.get("system_prompt", ""),
        height=120,
        key=f"{prefix}_prompt",
    )
    provider_options = ["", "openai", "ollama"]
    provider = st.selectbox(
        "Provider (trống = theo .env)",
        options=provider_options,
        index=provider_options.index(bot.get("provider") or ""),
        format_func=lambda value: value or "(theo .env)",
        key=f"{prefix}_provider",
    )
    chat_model = st.text_input(
        "Chat model (trống = theo .env)",
        value=bot.get("chat_model") or "",
        key=f"{prefix}_model",
    )
    use_temperature = st.checkbox(
        "Đặt temperature riêng",
        value=bot.get("temperature") is not None,
        key=f"{prefix}_use_temp",
    )
    temperature = None
    if use_temperature:
        temperature = st.slider(
            "Temperature", 0.0, 2.0,
            value=float(bot.get("temperature") or 0.2),
            step=0.05,
            key=f"{prefix}_temp",
        )
    return {
        "name": name,
        "system_prompt": system_prompt,
        "provider": provider or None,
        "chat_model": chat_model.strip() or None,
        "temperature": temperature,
    }


def render_bots_page(bots: list[dict]) -> None:
    st.markdown(
        """
        <div class="hero">
            <div class="hero-title">🤖 Cấu hình Bots</div>
            <div class="hero-sub">
                Mỗi bot là một persona với system prompt và model riêng.
                Provider/model để trống sẽ dùng cấu hình trong .env.
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    show_notice()

    for bot in bots:
        badge = " ⭐ mặc định" if bot.get("is_default") else ""
        with st.expander(f"{bot['name']}{badge}"):
            st.caption(
                f"Provider: {bot.get('provider') or '(theo .env)'} · "
                f"Model: {bot.get('chat_model') or '(theo .env)'} · "
                f"Temperature: {bot.get('temperature') if bot.get('temperature') is not None else '(mặc định)'}"
            )
            fields = _bot_form_fields(f"bot_{bot['id']}", bot)
            action_cols = st.columns(3)
            with action_cols[0]:
                if st.button("💾 Lưu", key=f"bot_save_{bot['id']}"):
                    try:
                        api_client.update_bot(bot["id"], **fields)
                        notify("success", f"Đã lưu bot `{fields['name']}`.")
                    except api_client.ApiError as exc:
                        notify("error", str(exc))
                    st.rerun()
            with action_cols[1]:
                if not bot.get("is_default") and st.button(
                    "⭐ Đặt mặc định", key=f"bot_default_{bot['id']}"
                ):
                    try:
                        api_client.set_default_bot(bot["id"])
                        notify("success", f"Bot `{bot['name']}` là mặc định.")
                    except api_client.ApiError as exc:
                        notify("error", str(exc))
                    st.rerun()
            with action_cols[2]:
                if st.session_state.confirm_delete_bot == bot["id"]:
                    if st.button("⚠️ Xác nhận xóa", key=f"bot_del_confirm_{bot['id']}"):
                        try:
                            api_client.delete_bot(bot["id"])
                            notify("success", f"Đã xóa bot `{bot['name']}`.")
                            if st.session_state.bot_id == bot["id"]:
                                st.session_state.bot_id = None
                                start_new_chat()
                        except api_client.ApiError as exc:
                            notify("error", str(exc))
                        st.session_state.confirm_delete_bot = None
                        st.rerun()
                elif st.button("🗑 Xóa bot", key=f"bot_del_{bot['id']}"):
                    st.session_state.confirm_delete_bot = bot["id"]
                    st.rerun()

    st.subheader("Tạo bot mới")
    fields = _bot_form_fields("new_bot")
    if st.button("➕ Tạo bot"):
        if not fields["name"].strip():
            st.error("Tên bot không được để trống.")
        else:
            try:
                created = api_client.create_bot(**fields)
                notify("success", f"Đã tạo bot `{created['name']}`.")
            except api_client.ApiError as exc:
                notify("error", str(exc))
            st.rerun()


# ----------------------------------------------------------------------
# Admin page
# ----------------------------------------------------------------------

def render_admin_page() -> None:
    st.markdown(
        """
        <div class="hero">
            <div class="hero-title">📊 Admin Analytics</div>
            <div class="hero-sub">
                Thống kê usage bằng DuckDB trên usage logs (SQLite):
                token, chi phí ước tính, độ trễ, theo model/bot/ngày.
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    show_notice()

    days = st.selectbox("Khoảng thời gian", [7, 30, 90, 365], index=1,
                        format_func=lambda value: f"{value} ngày gần nhất")
    try:
        summary = api_client.admin_usage(days=days)
        recent = api_client.admin_recent_usage(limit=50)
    except api_client.ApiError as exc:
        st.error(str(exc))
        return

    totals = summary["totals"]
    cols = st.columns(4)
    cols[0].metric("Lượt chat (LLM calls)", totals["chat_calls"])
    cols[1].metric("Tổng token", f"{totals['total_tokens']:,}")
    cost = totals.get("estimated_cost_usd")
    cols[2].metric(
        "Chi phí ước tính",
        f"${cost:.4f}" if cost is not None else "—",
        help="Chỉ tính cho model có giá trong bảng giá; Ollama local và "
             "model chưa có giá sẽ không tính.",
    )
    latency = totals.get("avg_chat_latency_ms")
    cols[3].metric(
        "Độ trễ chat trung bình",
        f"{latency:,.0f} ms" if latency else "—",
    )
    cols = st.columns(4)
    cols[0].metric("Embedding calls", totals["embedding_calls"])
    cols[1].metric("Ảnh đã tạo", totals["image_calls"])
    cols[2].metric("Lỗi", totals["error_calls"])
    cols[3].metric(
        "Conversations / tin nhắn",
        f"{summary['conversations']} / {summary['messages']}",
    )

    if summary["by_day"]:
        st.subheader("Token theo ngày")
        st.bar_chart(
            {row["day"]: row["total_tokens"] for row in summary["by_day"]}
        )
        st.subheader("Lượt chat theo ngày")
        st.bar_chart(
            {row["day"]: row["chat_calls"] for row in summary["by_day"]}
        )
    else:
        st.info("Chưa có usage nào trong khoảng thời gian này.")

    st.subheader("Theo model")
    if summary["by_model"]:
        st.dataframe(summary["by_model"], width="stretch",
                     hide_index=True)
    st.subheader("Theo bot")
    if summary["by_bot"]:
        st.dataframe(summary["by_bot"], width="stretch",
                     hide_index=True)

    st.subheader("Usage gần đây")
    if recent:
        st.dataframe(
            [
                {
                    "thời gian": row["created_at"],
                    "loại": row["kind"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "prompt tokens": row["prompt_tokens"],
                    "completion tokens": row["completion_tokens"],
                    "tổng": row["total_tokens"],
                    "độ trễ (ms)": row["latency_ms"],
                    "trạng thái": row["status"],
                }
                for row in recent
            ],
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption("Chưa có dòng usage nào.")


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------

def main() -> None:
    try:
        bots = api_client.list_bots()
    except api_client.ApiError as exc:
        st.error(str(exc))
        st.info(
            "Hãy chắc chắn backend API đang chạy: "
            "`docker compose up -d` rồi tải lại trang."
        )
        return

    render_sidebar(bots)

    page = st.session_state.page
    if page == "📚 Knowledge":
        render_knowledge_page()
    elif page == "🤖 Bots":
        render_bots_page(bots)
    elif page == "📊 Admin":
        render_admin_page()
    else:
        render_chat_page()


main()
