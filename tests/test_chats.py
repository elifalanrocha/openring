"""Vapi's /chat: a text conversation with an assistant."""

import httpx
import pytest

from openring import analysis, chats

from test_api import AUTH, make_client

ASSISTANT = {"name": "Desk", "firstMessage": "Hello!", "transcriber": {"provider": "deepgram", "language": "en"},
             "model": {"provider": "groq", "model": "openai/gpt-oss-20b",
                       "messages": [{"role": "system", "content": "You are {{who}}."}]},
             "voice": {"provider": "11labs", "voiceId": "x"}}


@pytest.fixture
def model(monkeypatch):
    seen = []

    async def complete(base, name, headers, messages, timeout):
        seen.append(messages)
        return f"answer {len(seen)}", {"prompt": 1000, "completion": 100}

    monkeypatch.setattr(analysis, "complete", complete)
    monkeypatch.setenv("GROQ_API_KEY", "fake")
    return seen


def test_a_chat_goes_on_from_the_previous_one(model):
    client = make_client()
    aid = client.post("/assistant", headers=AUTH, json=ASSISTANT).json()["id"]
    first = client.post("/chat", headers=AUTH, json={
        "assistantId": aid, "input": "hi", "assistantOverrides": {"variableValues": {"who": "Ana"}}})
    assert first.status_code == 201
    assert first.json()["output"] == [{"role": "assistant", "content": "answer 1"}] and first.json()["cost"] > 0
    assert [m["content"] for m in model[0]] == ["You are Ana.", "Hello!", "hi"]
    second = client.post("/chat", headers=AUTH, json={"previousChatId": first.json()["id"], "input": "and?"}).json()
    assert [m["content"] for m in model[1]][1:] == ["Hello!", "hi", "answer 1", "and?"]
    listed = client.get(f"/chat?assistantId={aid}", headers=AUTH).json()
    assert listed["metadata"]["totalItems"] == 2 and listed["results"][0]["id"] == second["id"]
    assert client.get(f"/chat/{second['id']}", headers=AUTH).status_code == 200
    assert client.delete(f"/chat/{second['id']}", headers=AUTH).status_code == 200
    assert client.get(f"/chat/{second['id']}", headers=AUTH).status_code == 404


def test_a_transient_assistant_is_not_kept_with_the_chat(model):
    client = make_client()
    made = client.post("/chat", headers=AUTH, json={"assistant": ASSISTANT, "input": "hi"}).json()
    assert "assistant" not in made and "assistantId" not in made


@pytest.mark.parametrize("body", [
    {"input": "hi"}, {"assistant": ASSISTANT}, {"assistant": ASSISTANT, "input": "  "},
    {"assistant": ASSISTANT, "input": [{"role": "tool", "content": "x"}]},
    {"assistant": ASSISTANT, "input": "hi", "stream": True}, {"assistant": ASSISTANT, "input": "hi", "squadId": "s"},
    {"assistant": ASSISTANT, "input": "x" * (chats.MAX_CHARS + 1)},
])
def test_what_it_cant_do_is_refused(model, body):
    assert make_client().post("/chat", headers=AUTH, json=body).status_code == 400
    assert not model


def test_a_model_that_fails_is_a_502_without_its_address(monkeypatch):
    async def complete(*_):
        raise httpx.ConnectError("https://secret.example/key")

    monkeypatch.setattr(analysis, "complete", complete)
    client = make_client()
    answer = client.post("/chat", headers=AUTH, json={"assistant": ASSISTANT, "input": "hi"})
    assert answer.status_code == 502 and "secret" not in answer.text
    assert client.get("/chat", headers=AUTH).json()["results"] == []
    assert client.post("/chat", json={}).status_code == 401
