import os
import math
import re
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv
from openai import APIConnectionError, BadRequestError
sys.path.insert(0, os.path.dirname(__file__))

try:
    from .ingest import build_index, embed_texts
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
        get_collection_info,
        search_similar,
    )
    from .request_context import get_llm_overrides, record_usage
except ImportError:  # pragma: no cover - fallback for direct script execution
    from ingest import build_index, embed_texts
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
        get_collection_info,
        search_similar,
    )
    from request_context import get_llm_overrides, record_usage

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TOP_K = int(os.getenv("RAG_TOP_K", "5"))
DEFAULT_CANDIDATE_K = int(os.getenv("RAG_CANDIDATE_K", "20"))
DEFAULT_MMR_LAMBDA = float(os.getenv("RAG_MMR_LAMBDA", "0.75"))


def ensure_index_ready():
    if count_points() == 0:
        build_index(force=True)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[\wÀ-ỹ]+", text.lower(), flags=re.UNICODE)


def _lexical_scores(query: str, documents: list[str]) -> list[float]:
    """BM25 scores over the semantic candidate pool."""
    query_terms = Counter(_tokens(query))
    tokenized = [_tokens(document) for document in documents]
    if not query_terms or not tokenized:
        return [0.0] * len(documents)

    avg_length = sum(map(len, tokenized)) / max(len(tokenized), 1)
    document_frequency = Counter()
    for tokens in tokenized:
        document_frequency.update(set(tokens) & query_terms.keys())

    scores = []
    for tokens in tokenized:
        frequencies = Counter(tokens)
        score = 0.0
        for term, query_frequency in query_terms.items():
            df = document_frequency[term]
            idf = math.log(1 + (len(tokenized) - df + 0.5) / (df + 0.5))
            tf = frequencies[term]
            denominator = tf + 1.5 * (1 - 0.75 + 0.75 * len(tokens) / max(avg_length, 1))
            score += query_frequency * idf * (tf * 2.5 / denominator if denominator else 0.0)
        scores.append(score)
    return scores


def _normalize(values: list[float], reverse: bool = False) -> list[float]:
    if not values:
        return []
    low, high = min(values), max(values)
    if math.isclose(low, high):
        return [1.0] * len(values)
    else:
        normalized = [(value - low) / (high - low) for value in values]
    return [1.0 - value for value in normalized] if reverse else normalized


def _jaccard_similarity(left: str, right: str) -> float:
    left_tokens, right_tokens = set(_tokens(left)), set(_tokens(right))
    union = left_tokens | right_tokens
    return len(left_tokens & right_tokens) / len(union) if union else 0.0


def _mmr_select(candidates: list[dict], top_k: int, mmr_lambda: float) -> list[dict]:
    selected: list[dict] = []
    remaining = list(candidates)
    while remaining and len(selected) < top_k:
        def mmr(candidate):
            redundancy = max(
                (_jaccard_similarity(candidate["content"], item["content"]) for item in selected),
                default=0.0,
            )
            return mmr_lambda * candidate["relevance_score"] - (1 - mmr_lambda) * redundancy

        best = max(remaining, key=mmr)
        best["rerank_score"] = mmr(best)
        selected.append(best)
        remaining.remove(best)
    return selected


def retrieve_context(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    candidate_k: int = DEFAULT_CANDIDATE_K,
    mmr_lambda: float = DEFAULT_MMR_LAMBDA,
):
    ensure_index_ready()
    query_embedding = embed_texts([query])[0]
    # Nếu embedding model đã đổi (vd OpenAI 1536 chiều -> Ollama
    # nomic-embed-text 768 chiều), collection cũ không tương thích và
    # Qdrant sẽ báo 400 "Vector dimension error". Train lại toàn bộ
    # thay vì để lỗi đó lọt ra chat.
    info = get_collection_info()
    if info is not None and info["vector_size"] != len(query_embedding):
        print(
            f"Kích thước vector đã đổi ({info['vector_size']} -> "
            f"{len(query_embedding)}), train lại knowledge..."
        )
        build_index(force=True)
    available = count_points()
    candidate_count = min(available, max(top_k, candidate_k))
    if candidate_count == 0:
        return []
    # Qdrant trả cosine similarity (cao = giống). Chroma trước đây trả
    # distance (thấp = giống) nên phải đảo chiều; với Qdrant thì không.
    hits = search_similar(query_embedding, limit=candidate_count)

    documents = [hit["content"] for hit in hits]
    lexical_scores = _lexical_scores(query, documents)
    semantic_scores = _normalize([hit["score"] for hit in hits])
    normalized_lexical = _normalize(lexical_scores)

    contexts = []
    for hit, semantic, lexical in zip(hits, semantic_scores, normalized_lexical):
        contexts.append(
            {
                "source": hit["source"],
                "chunk_index": str(hit["chunk_index"]),
                "content": hit["content"],
                # Giữ key "distance" cho tương thích code cũ:
                # distance = 1 - cosine similarity.
                "distance": 1.0 - hit["score"],
                "semantic_score": semantic,
                "lexical_score": lexical,
                "relevance_score": 0.7 * semantic + 0.3 * lexical,
            }
        )
    contexts.sort(key=lambda item: item["relevance_score"], reverse=True)
    return _mmr_select(contexts, top_k=top_k, mmr_lambda=mmr_lambda)


def format_context(contexts):
    if not contexts:
        return ""

    parts = []
    for context in contexts:
        parts.append(
            f"Source: {context['source']} [chunk {context['chunk_index']}]\n{context['content']}"
        )
    return "\n\n---\n\n".join(parts)


def _trim_conversation(conversation_history, max_messages: int = 10, max_chars: int = 12000):
    """Keep bounded user/assistant context for the current chat session."""
    history = []
    total_chars = 0
    for message in reversed(conversation_history or []):
        role = message.get("role")
        content = message.get("content", "")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content:
            continue
        if len(history) >= max_messages or total_chars + len(content) > max_chars:
            break
        history.append({"role": role, "content": content})
        total_chars += len(content)
    return list(reversed(history))


def _create_chat_completion(client, request: dict):
    """Gọi chat completions, tự bỏ tham số model không hỗ trợ.

    Một số model mới (vd reasoning model như gpt-6-luna) chỉ chấp nhận
    temperature mặc định (=1) và báo 400 khi nhận temperature khác; một
    số endpoint không nhận stream_options. Khi API báo 400 về tham số
    nào thì lược bỏ đúng tham số đó rồi thử lại (tối đa 3 lần); lỗi 400
    khác thì giữ nguyên.
    """
    current = dict(request)
    last_exc: BadRequestError | None = None
    for _ in range(3):
        try:
            return client.chat.completions.create(**current)
        except BadRequestError as exc:
            last_exc = exc
            message = str(exc).lower()
            changed = False
            for param in ("temperature", "stream_options"):
                if param in message and param in current:
                    current.pop(param)
                    changed = True
            if not changed:
                raise
    raise last_exc


def _chat_target() -> tuple[str, str]:
    """(provider, model) cho chat, ưu tiên override của bot nếu có."""
    overrides = get_llm_overrides()
    provider = overrides.get("provider") or get_provider("chat")
    model = overrides.get("chat_model") or get_model("chat", provider)
    return provider, model


def _usage_dict(provider: str, model: str, usage) -> dict:
    prompt_tokens = getattr(usage, "prompt_tokens", None) if usage else None
    completion_tokens = (
        getattr(usage, "completion_tokens", None) if usage else None
    )
    record_usage("chat", provider, model, prompt_tokens, completion_tokens)
    total = None
    if prompt_tokens is not None or completion_tokens is not None:
        total = (prompt_tokens or 0) + (completion_tokens or 0)
    return {
        "provider": provider,
        "model": model,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total,
    }


def _build_chat_request(prompt, system_prompt, temperature,
                        conversation_history, response_format):
    provider, model = _chat_target()
    request = {
        "model": model,
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": system_prompt},
            *_trim_conversation(conversation_history),
            {"role": "user", "content": prompt},
        ],
    }
    if response_format:
        request["response_format"] = response_format
    return provider, model, request


def generate_text_with_usage(
    prompt: str,
    system_prompt: str,
    temperature: float = 0.4,
    conversation_history=None,
    response_format: dict | None = None,
) -> tuple[str, dict]:
    """Như generate_text nhưng trả thêm usage (token, provider, model)."""
    provider, model, request = _build_chat_request(
        prompt, system_prompt, temperature, conversation_history, response_format
    )
    client = get_client(provider)
    try:
        response = _create_chat_completion(client, request)
    except APIConnectionError as exc:
        # SDK chỉ báo "Connection error." nên thêm hướng dẫn cụ thể.
        raise RuntimeError(connection_error_hint(provider)) from exc
    text = response.choices[0].message.content or ""
    return text, _usage_dict(provider, model, getattr(response, "usage", None))


def generate_text(
    prompt: str,
    system_prompt: str,
    temperature: float = 0.4,
    conversation_history=None,
    response_format: dict | None = None,
) -> str:
    text, _usage = generate_text_with_usage(
        prompt,
        system_prompt,
        temperature=temperature,
        conversation_history=conversation_history,
        response_format=response_format,
    )
    return text


def stream_text(
    prompt: str,
    system_prompt: str,
    temperature: float = 0.4,
    conversation_history=None,
):
    """Stream câu trả lời từng đoạn text (generator).

    Usage được ghi vào collector của request khi stream kết thúc
    (chunk cuối chứa usage nếu provider hỗ trợ stream_options).
    """
    provider, model, request = _build_chat_request(
        prompt, system_prompt, temperature, conversation_history, None
    )
    request["stream"] = True
    request["stream_options"] = {"include_usage": True}
    client = get_client(provider)
    try:
        stream = _create_chat_completion(client, request)
    except APIConnectionError as exc:
        raise RuntimeError(connection_error_hint(provider)) from exc

    usage = None
    try:
        for chunk in stream:
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            content = getattr(delta, "content", None)
            if content:
                yield content
    except APIConnectionError as exc:
        raise RuntimeError(connection_error_hint(provider)) from exc
    finally:
        _usage_dict(provider, model, usage)


_RAG_GROUNDING_INSTRUCTION = (
    "Use retrieved context when it helps, but do not limit yourself to it. "
    "If the context is missing or insufficient, answer from your own knowledge and clearly state that the answer is not fully grounded in the current knowledge base. "
    "Be concise, practical, and use markdown where helpful."
)

_DEFAULT_SYSTEM_PROMPT = (
    "You are a personal RAG assistant. " + _RAG_GROUNDING_INSTRUCTION
)


def _prepare_answer(query: str, system_prompt: str | None,
                    top_k: int, temperature: float | None):
    """Chuẩn bị (system_message, user_message, sources, temperature)
    cho 1 lượt trả lời RAG. system_prompt là persona của bot (nếu có),
    được ghép với hướng dẫn grounding thay vì thay thế hoàn toàn."""
    rag_enabled = os.getenv("RAG_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    contexts = retrieve_context(query, top_k=top_k) if rag_enabled else []
    context_text = format_context(contexts)
    sources = [
        {
            "source": context["source"],
            "chunk_index": context["chunk_index"],
            "score": round(context.get("semantic_score", 0.0), 4),
        }
        for context in contexts
    ]

    if system_prompt and system_prompt.strip():
        system_message = system_prompt.strip() + "\n\n" + _RAG_GROUNDING_INSTRUCTION
    else:
        system_message = _DEFAULT_SYSTEM_PROMPT

    if context_text:
        user_message = f"Context:\n{context_text}\n\nQuestion:\n{query}"
    elif rag_enabled:
        user_message = (
            "No relevant context was retrieved from the knowledge base. "
            "Answer the question using your own knowledge, and if useful mention that the answer is not grounded in local documents.\n\n"
            f"Question:\n{query}"
        )
    else:
        user_message = query

    if temperature is None:
        temperature = get_llm_overrides().get("temperature")
    if temperature is None:
        temperature = 0.2

    return system_message, user_message, sources, temperature


def answer_query_detailed(
    query: str,
    system_prompt: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    conversation_history=None,
    temperature: float | None = None,
) -> dict:
    """Trả lời RAG kèm sources + usage, cho API dùng."""
    system_message, user_message, sources, temperature = _prepare_answer(
        query, system_prompt, top_k, temperature
    )
    answer, usage = generate_text_with_usage(
        user_message,
        system_message,
        temperature=temperature,
        conversation_history=conversation_history,
    )
    return {"answer": answer, "sources": sources, "usage": usage}


def answer_query_stream(
    query: str,
    system_prompt: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    conversation_history=None,
    temperature: float | None = None,
):
    """Stream câu trả lời RAG. Yield dict sự kiện:
    {"type": "sources", "sources": [...]} rồi nhiều
    {"type": "token", "content": "..."}."""
    system_message, user_message, sources, temperature = _prepare_answer(
        query, system_prompt, top_k, temperature
    )
    yield {"type": "sources", "sources": sources}
    for token in stream_text(
        user_message,
        system_message,
        temperature=temperature,
        conversation_history=conversation_history,
    ):
        yield {"type": "token", "content": token}


def answer_query(
    query: str,
    system_prompt: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    conversation_history=None,
):
    return answer_query_detailed(
        query,
        system_prompt=system_prompt,
        top_k=top_k,
        conversation_history=conversation_history,
    )["answer"]


if __name__ == "__main__":
    result = build_index(force=False)
    print(f"Vector index ready in Qdrant collection {QDRANT_COLLECTION} at {QDRANT_URL}.")
    print(f"Indexed chunks: {result.get('chunks', 'unknown')}")
    print("Type 'exit' to quit.")
    while True:
        question = input("\nAsk: ").strip()
        if question.lower() in {"exit", "quit"}:
            break
        print("\nAnswer:\n")
        print(answer_query(question))
