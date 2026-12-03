"""Chọn model theo loại yêu cầu. Câu ngắn đi model nhẹ, tổng hợp và sửa block đi model mạnh."""

from app.config import LLM_MODEL, LLM_MODEL_FAST


def choose_model(
    prompt: str,
    *,
    mode: str,
    passage_count: int,
    scope: str,
    attachment_count: int,
) -> tuple[str, str]:
    strong = LLM_MODEL
    fast = LLM_MODEL_FAST or strong
    if mode == "edit":
        return strong, "edit"
    long_question = len(prompt.strip()) > 280
    many_sources = passage_count >= 4
    broad_scope = scope == "workspace" or attachment_count > 0
    if long_question or many_sources or broad_scope:
        return strong, "synthesis"
    return fast, "lookup"
