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

    async def ask(base, name, headers, messages, timeout, tools=None):
        seen.append(messages)
        return {"content": f"answer {len(seen)}"}, {"prompt": 1000, "completion": 100}

    monkeypatch.setattr(analysis, "ask", ask)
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
    {"assistant": {"model": "x"}, "input": "hi"}, {"assistant": {"model": {"tools": ["x"]}}, "input": "hi"},
    {"assistant": {"model": {"messages": "x"}}, "input": "hi"}, {"assistant": {"model": {"toolIds": 5}}, "input": "hi"},
    {"assistant": ASSISTANT, "assistantOverrides": {"model": 5}, "input": "hi"},
])
def test_what_it_cant_do_is_refused(model, body):
    assert make_client().post("/chat", headers=AUTH, json=body).status_code == 400
    assert not model


def test_a_model_that_fails_is_a_502_without_its_address(monkeypatch):
    async def ask(*_):
        raise httpx.ConnectError("https://secret.example/key")

    monkeypatch.setattr(analysis, "ask", ask)
    client = make_client()
    answer = client.post("/chat", headers=AUTH, json={"assistant": ASSISTANT, "input": "hi"})
    assert answer.status_code == 502 and "secret" not in answer.text
    assert client.get("/chat", headers=AUTH).json()["results"] == []
    assert client.post("/chat", json={}).status_code == 401


LOOKUP = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
          "server": {"url": "https://example.com/tool"}}
WITH_TOOLS = {**ASSISTANT, "model": {**ASSISTANT["model"], "tools": [LOOKUP, {"type": "endCall"}]}}


def _scripted(monkeypatch, *answers):
    """The model says each of `answers` in turn (an exception is raised); the tool's server answers "shipped"."""
    asked, ran = [], []

    async def ask(base, name, headers, messages, timeout, tools=None):
        asked.append((messages, tools))
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer, {"prompt": 10, "completion": 1}

    async def call_server(tool, call_id, arguments, **_):
        ran.append(arguments)
        return "shipped"

    monkeypatch.setattr(analysis, "ask", ask)
    monkeypatch.setattr(chats.tools, "call_server", call_server)
    monkeypatch.setenv("GROQ_API_KEY", "fake")
    return asked, ran


CALL = {"content": None, "tool_calls": [{"id": "t1", "function": {"name": "lookup", "arguments": '{"order": "7"}'}}]}


def test_a_tool_runs_and_the_model_reads_its_result(monkeypatch):
    asked, ran = _scripted(monkeypatch, CALL, {"content": "It shipped."}, {"content": "Yes."})
    client = make_client()
    made = client.post("/chat", headers=AUTH, json={"assistant": WITH_TOOLS, "input": "where is 7?"}).json()
    assert ran == [{"order": "7"}]
    assert [m["role"] for m in made["output"]] == ["assistant", "tool", "assistant"]
    assert made["output"][-1]["content"] == "It shipped."
    assert [t["function"]["name"] for t in asked[0][1]] == ["lookup"]  # endCall acts on a phone line: not offered
    assert asked[1][0][-1] == {"role": "tool", "tool_call_id": "t1", "content": "shipped"}
    client.post("/chat", headers=AUTH, json={"previousChatId": made["id"], "assistant": WITH_TOOLS, "input": "sure?"})
    assert [m["role"] for m in asked[2][0]].count("tool") == 1  # the next turn remembers it


def test_a_model_that_keeps_calling_tools_is_stopped(monkeypatch):
    asked, ran = _scripted(monkeypatch, CALL)
    answer = make_client().post("/chat", headers=AUTH, json={"assistant": WITH_TOOLS, "input": "hi"})
    assert answer.status_code == 201 and len(ran) == chats.MAX_TOOL_ROUNDS and asked[-1][1] is None


def test_a_model_that_fails_after_a_tool_ran_is_not_an_error(monkeypatch):
    _, ran = _scripted(monkeypatch, CALL, httpx.ConnectError("x"))
    answer = make_client().post("/chat", headers=AUTH, json={"assistant": WITH_TOOLS, "input": "book it"})
    assert answer.status_code == 201 and len(ran) == 1
    assert answer.json()["output"][-1]["content"] == chats.NO_ANSWER
