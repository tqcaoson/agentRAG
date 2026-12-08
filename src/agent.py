"""Agent điều phối: phân loại yêu cầu rồi gọi tool/RAG tương ứng.

Hai lối vào chính cho API:
- ``run_agent(...)``: chạy đồng bộ, trả dict kết quả đầy đủ.
- ``run_agent_stream(...)``: generator yield sự kiện cho SSE
  (status / sources / token), kết thúc bằng sự kiện ``result`` chứa
  đáp án đầy đủ để API lưu DB.

Cấu hình bot (provider/model/temperature) được API đặt qua
request_context trước khi gọi; ở đây chỉ dùng ``bot["system_prompt"]``
làm persona. ``simple_agent`` giữ nguyên hành vi cũ cho CLI.
"""

import mimetypes
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

try:
    from .query import answer_query_detailed, answer_query_stream, stream_text
    from .tools import (
        GeneratedArtifact,
        build_file_request,
        build_project_report_prompt,
        build_weekly_plan_prompt,
        clean_generated_file_content,
        generate_excel_from_request,
        generate_file_from_request,
        generate_image_from_request,
        is_excel_generation_request,
        is_file_generation_request,
        is_image_generation_request,
        summarize_tasks,
    )
except ImportError:  # pragma: no cover - fallback for direct script execution
    from query import answer_query_detailed, answer_query_stream, stream_text
    from tools import (
        GeneratedArtifact,
        build_file_request,
        build_project_report_prompt,
        build_weekly_plan_prompt,
        clean_generated_file_content,
        generate_excel_from_request,
        generate_file_from_request,
        generate_image_from_request,
        is_excel_generation_request,
        is_file_generation_request,
        is_image_generation_request,
        summarize_tasks,
    )


def _route(user_request: str) -> str:
    req = user_request.lower()
    if is_image_generation_request(user_request):
        return "image"
    if is_excel_generation_request(user_request):
        return "excel"
    if is_file_generation_request(user_request):
        return "file"
    if any(k in req for k in ["weekly", "week", "plan", "kế hoạch", "7 ngày"]):
        return "weekly"
    if any(k in req for k in ["task", "todo", "việc cần làm", "công việc"]):
        return "tasks"
    if any(k in req for k in ["report", "báo cáo", "project summary", "tóm tắt project"]):
        return "report"
    return "knowledge"


def _bot_system_prompt(bot: dict | None) -> str | None:
    if bot and (bot.get("system_prompt") or "").strip():
        return bot["system_prompt"].strip()
    return None


def _file_artifact(filename: str, content: str) -> GeneratedArtifact:
    mime_type = mimetypes.guess_type(filename)[0] or "text/plain"
    return GeneratedArtifact(
        filename=filename,
        data=content.encode("utf-8"),
        mime_type=mime_type,
        preview=f"Đã tạo file `{filename}` theo yêu cầu của bạn.",
    )


def _result(kind: str, answer: str, sources=None, artifact=None) -> dict:
    return {
        "kind": kind,
        "answer": answer,
        "sources": sources or [],
        "artifact": artifact,
    }


def run_agent(user_request: str, conversation_history=None,
              bot: dict | None = None) -> dict:
    """Chạy agent đồng bộ. Trả dict {kind, answer, sources, artifact}."""
    kind = _route(user_request)
    system_prompt = _bot_system_prompt(bot)

    if kind == "image":
        artifact = generate_image_from_request(user_request, conversation_history)
        return _result(kind, artifact.preview, artifact=artifact)
    if kind == "excel":
        artifact = generate_excel_from_request(user_request, conversation_history)
        return _result(kind, artifact.preview, artifact=artifact)
    if kind == "file":
        filename, _system = build_file_request(user_request)
        content = generate_file_from_request(user_request, conversation_history)
        return _result(kind, content, artifact=_file_artifact(filename, content))
    if kind == "weekly":
        detailed = answer_query_detailed(
            build_weekly_plan_prompt(),
            system_prompt=system_prompt,
            conversation_history=conversation_history,
        )
        return _result(kind, detailed["answer"], sources=detailed["sources"])
    if kind == "tasks":
        return _result(kind, summarize_tasks())
    if kind == "report":
        detailed = answer_query_detailed(
            build_project_report_prompt(),
            system_prompt=system_prompt,
            conversation_history=conversation_history,
        )
        return _result(kind, detailed["answer"], sources=detailed["sources"])

    detailed = answer_query_detailed(
        user_request,
        system_prompt=system_prompt,
        conversation_history=conversation_history,
    )
    return _result(kind, detailed["answer"], sources=detailed["sources"])


_STATUS_MESSAGES = {
    "knowledge": "Đang tìm trong knowledge...",
    "weekly": "Đang lập kế hoạch tuần...",
    "report": "Đang viết báo cáo...",
    "file": "Đang tạo file...",
    "image": "Đang tạo ảnh...",
    "excel": "Đang tạo file Excel...",
    "tasks": "Đang tổng hợp công việc...",
}


def run_agent_stream(user_request: str, conversation_history=None,
                     bot: dict | None = None):
    """Chạy agent dạng stream. Yield sự kiện dict:

    - {"type": "status", "stage": kind, "message": str}
    - {"type": "sources", "sources": [...]}
    - {"type": "token", "content": str}
    - {"type": "result", "result": {kind, answer, sources, artifact}}
      (sự kiện cuối, API dùng để lưu DB rồi phát "done" cho client)
    """
    kind = _route(user_request)
    system_prompt = _bot_system_prompt(bot)
    yield {"type": "status", "stage": kind, "message": _STATUS_MESSAGES[kind]}

    if kind in {"knowledge", "weekly", "report"}:
        if kind == "knowledge":
            prompt = user_request
        elif kind == "weekly":
            prompt = build_weekly_plan_prompt()
        else:
            prompt = build_project_report_prompt()
        answer_parts: list[str] = []
        sources: list = []
        for event in answer_query_stream(
            prompt,
            system_prompt=system_prompt,
            conversation_history=conversation_history,
        ):
            if event["type"] == "sources":
                sources = event["sources"]
            elif event["type"] == "token":
                answer_parts.append(event["content"])
            yield event
        yield {
            "type": "result",
            "result": _result(kind, "".join(answer_parts), sources=sources),
        }
        return

    if kind == "file":
        filename, file_system_prompt = build_file_request(user_request)
        parts: list[str] = []
        for token in stream_text(
            user_request,
            file_system_prompt,
            temperature=0.7,
            conversation_history=conversation_history,
        ):
            parts.append(token)
            yield {"type": "token", "content": token}
        content = clean_generated_file_content("".join(parts))
        yield {
            "type": "result",
            "result": _result(
                kind, content, artifact=_file_artifact(filename, content)
            ),
        }
        return

    # image / excel / tasks: không stream token, chạy đồng bộ rồi trả result.
    result = run_agent(user_request, conversation_history, bot=bot)
    if kind == "tasks":
        yield {"type": "token", "content": result["answer"]}
    yield {"type": "result", "result": result}


def simple_agent(user_request: str, conversation_history=None):
    """Hành vi cũ cho CLI: trả text, hoặc GeneratedArtifact với ảnh/Excel."""
    result = run_agent(user_request, conversation_history)
    if result["kind"] in {"image", "excel"} and result["artifact"] is not None:
        return result["artifact"]
    return result["answer"]


if __name__ == "__main__":
    print("Simple Home Agent is ready. Type 'exit' to quit.")
    while True:
        request = input("\nRequest: ").strip()
        if request.lower() in {"exit", "quit"}:
            break
        print("\nResult:\n")
        print(simple_agent(request))
