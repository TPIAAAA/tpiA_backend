"""文件解析用 Gemini、Agent profile 用 Modal Qwen 的分工（app/llm/adapter.py）。"""
import json

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.core import config
from app.llm.adapter import (GeminiLLMAdapter, LLMConfigError, LLMError, ModalLLMAdapter, agent_llm,
                             document_llm)
from app.main import app


def _reply(payload, finish="STOP"):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]},
                            "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 3},
            "modelVersion": "gemini-test-001"}


def _adapter(handler, **kw):
    return GeminiLLMAdapter(api_key="g-key", model="gemini-test", log_dir=None,
                            client=httpx2.Client(transport=httpx2.MockTransport(handler)), **kw)


def test_gemini_sends_instructions_as_system_and_schema_as_json_schema():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers["x-goog-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json=_reply({"facts": []}))

    adapter = _adapter(handler)
    out = adapter.generate_json("p", {"instructions": "RULES", "untrusted_document": ["x"]}, "S",
                                schema={"type": "object"})

    assert out == {"facts": []}
    assert seen["url"].endswith("/models/gemini-test:generateContent")
    assert seen["key"] == "g-key"
    body = seen["body"]
    assert "RULES" in body["systemInstruction"]["parts"][0]["text"]
    user = body["contents"][0]["parts"][0]["text"]
    assert "RULES" not in user and "untrusted_document" in user
    assert body["generationConfig"]["responseJsonSchema"] == {"type": "object"}
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    call = adapter.calls[0]
    assert (call.model_version, call.input_tokens, call.output_tokens) == ("gemini-test-001", 12, 3)


def test_gemini_retries_without_schema_when_schema_is_rejected():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "responseJsonSchema" in body["generationConfig"]:
            return httpx2.Response(400, json={"error": {"message": "Invalid JSON schema: $defs"}})
        return httpx2.Response(200, json=_reply({"ok": True}))

    assert _adapter(handler).generate_json("p", {}, "S", schema={"type": "object"}) == {"ok": True}
    assert len(bodies) == 2 and "responseJsonSchema" not in bodies[1]["generationConfig"]


def test_gemini_ignores_thought_parts():
    def handler(request):
        data = _reply({"a": 1})
        data["candidates"][0]["content"]["parts"].insert(0, {"text": "thinking…", "thought": True})
        return httpx2.Response(200, json=data)

    assert _adapter(handler).generate_json("p", {}, "S") == {"a": 1}


@pytest.mark.parametrize("response, message", [
    (httpx2.Response(403, json={"error": {"message": "API key not valid"}}), "Gemini API 錯誤 403"),
    (httpx2.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}), "SAFETY"),
    (httpx2.Response(200, json=_reply({}, finish="MAX_TOKENS")), "MAX_TOKENS"),
])
def test_gemini_errors_are_explicit(response, message):
    with pytest.raises(LLMError, match=message):
        _adapter(lambda request: response, max_retries=0).generate_json("p", {}, "S")


def test_gemini_requires_key():
    with pytest.raises(LLMConfigError, match="GEMINI_API_KEY"):
        GeminiLLMAdapter(api_key="").generate_json("p", {}, "S")


def test_documents_use_gemini_and_agents_use_modal(monkeypatch):
    monkeypatch.setattr(config, "DOCUMENT_LLM_PROVIDER", "gemini")
    assert isinstance(document_llm(), GeminiLLMAdapter)
    assert isinstance(agent_llm(), ModalLLMAdapter)
    monkeypatch.setattr(config, "DOCUMENT_LLM_PROVIDER", "modal")
    assert isinstance(document_llm(), ModalLLMAdapter)
    monkeypatch.setattr(config, "DOCUMENT_LLM_PROVIDER", "openai")
    with pytest.raises(LLMConfigError, match="DOCUMENT_LLM_PROVIDER"):
        document_llm()


def test_knowledge_api_without_gemini_key_is_503(monkeypatch):
    monkeypatch.setattr(config, "DOCUMENT_LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    with TestClient(app) as client:
        r = client.post("/api/v1/documents/knowledge",
                        files={"file": ("plan.md", "# 活動\n".encode(), "text/markdown")})
    assert r.status_code == 503 and "GEMINI_API_KEY" in r.json()["detail"]
