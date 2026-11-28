from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import pytest

import mistralai.workflows as workflows
from mistralai.workflows.plugins.mistralai.connectors import ConnectorClient
from mistralai.workflows.testing import TEST_TASK_QUEUE, create_test_worker

from worker.entrypoints import worker as worker_entrypoint
from worker.workflows.gmail_digest import (
    DigestInput,
    DigestOutput,
    GmailInboxDigest,
    ThreadDigest,
    _clean_text,
    _compact_thread,
    _extract_tool_json,
    _thread_ids,
    fetch_gmail_thread,
    search_gmail_threads,
)


def _thread(thread_id: str, sender: str, subject: str, body: str, date: str = "2025-01-01") -> dict[str, Any]:
    return {
        "id": thread_id,
        "messages": [
            {
                "id": f"{thread_id}-msg-0",
                "sender": sender,
                "subject": subject,
                "date": date,
                "snippet": body,
                "plaintextBody": body,
                "toRecipients": ["moi@example.com"],
            }
        ],
    }


def _tool_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


def make_fake_call_tool(threads: list[dict[str, Any]]):
    by_id = {t["id"]: t for t in threads}
    calls: list[tuple[str, dict[str, Any] | None]] = []

    async def fake_call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None):
        calls.append((tool_name, arguments))
        if tool_name == "search_threads":
            return _tool_envelope({"threads": threads, "nextPageToken": None})
        if tool_name == "get_thread":
            return _tool_envelope(by_id[arguments["threadId"]])
        raise AssertionError(f"Outil inattendu : {tool_name}")

    return fake_call_tool, calls


@workflows.activity(name="gmail-summarize")
async def fake_summarize(payload: list[dict[str, Any]]) -> DigestOutput:
    emails = [
        ThreadDigest(
            thread_id=item["thread_id"],
            sender=item["sender"],
            subject=item["subject"],
            language="es",
            summary="Resumen de prueba.",
            needs_reply=True,
        )
        for item in payload
    ]
    return DigestOutput(
        matched_threads=len(payload),
        summarized_threads=len(payload),
        digest_fr="Synthèse de test.",
        emails=emails,
    )


async def _run_digest(env, test_worker, digest_input: DigestInput) -> DigestOutput:
    handle = await env.client.start_workflow(
        "gmail_inbox_digest",
        digest_input.model_dump(),
        id="test-gmail-digest",
        task_queue=TEST_TASK_QUEUE,
        execution_timeout=dt.timedelta(seconds=10),
    )
    result = await asyncio.wait_for(handle.result(), 15)
    payload = result.get("result", result) if isinstance(result, dict) else result
    return DigestOutput.model_validate(payload)


def test_extract_tool_json():
    envelope = _tool_envelope({"threads": []})
    assert _extract_tool_json(envelope) == {"threads": []}
    assert _extract_tool_json({"threads": []}) == {"threads": []}
    with pytest.raises(ValueError):
        _extract_tool_json({"content": [{"text": "pas du json"}]})
    with pytest.raises(ValueError):
        _extract_tool_json("inattendu")


def test_clean_text():
    assert _clean_text("  Bonjour\n\t le  monde  ") == "Bonjour le monde"
    assert _clean_text(None) == ""
    assert _clean_text(42) == ""


def test_thread_ids():
    search = {"threads": [{"id": "a"}, {"id": "b"}, {"id": ""}, "pas-un-dict", {"id": "c"}]}
    assert _thread_ids(search) == ["a", "b", "c"]
    assert _thread_ids({}) == []
    assert _thread_ids({"threads": None}) == []


def test_compact_thread():
    thread = {
        "id": "t1",
        "messages": [
            {
                "sender": "Ana <ana@example.com>",
                "subject": "  Reunión   mañana  ",
                "date": "2025-01-01",
                "snippet": "ancien",
                "toRecipients": ["moi@example.com"],
            },
            {
                "sender": "Moi",
                "subject": "Re: Reunión",
                "date": "2025-01-02",
                "plaintextBody": "Réponse\n\n avec des  sauts",
            },
        ],
    }
    compact = _compact_thread(thread, max_body_chars=50)
    assert compact["thread_id"] == "t1"
    assert compact["sender"] == "Ana <ana@example.com>"
    assert compact["subject"] == "Reunión mañana"
    assert compact["date"] == "2025-01-02"
    assert compact["message_count"] == 2
    assert compact["body"] == "Réponse avec des sauts"
    long_body = "x" * 100
    compact_truncated = _compact_thread(
        {"id": "t2", "messages": [{"plaintextBody": long_body}]}, max_body_chars=50
    )
    assert len(compact_truncated["body"]) == 50


async def test_workflow_empty_inbox(temporal_env, monkeypatch):
    fake_call_tool, calls = make_fake_call_tool([])
    monkeypatch.setattr(ConnectorClient, "call_tool", fake_call_tool)
    async with create_test_worker(
        env=temporal_env,
        workflows=[GmailInboxDigest],
        activities=[search_gmail_threads, fetch_gmail_thread, fake_summarize],
        task_queue=TEST_TASK_QUEUE,
    ):
        result = await _run_digest(
            temporal_env, None, DigestInput(query="in:inbox is:unread", max_threads=5)
        )
    assert result.matched_threads == 0
    assert result.summarized_threads == 0
    assert result.emails == []
    assert "Aucun email" in result.digest_fr
    tool_names = [name for name, _ in calls]
    assert "search_threads" in tool_names
    assert "get_thread" not in tool_names


async def test_workflow_summarizes_threads(temporal_env, monkeypatch):
    threads = [
        _thread("t1", "Ana <ana@example.com>", "Reunión mañana", "¿Puedes confirmar la reunión?"),
        _thread("t2", "Luis <luis@example.com>", "Factura de enero", "Adjunto la factura."),
    ]
    fake_call_tool, calls = make_fake_call_tool(threads)
    monkeypatch.setattr(ConnectorClient, "call_tool", fake_call_tool)
    async with create_test_worker(
        env=temporal_env,
        workflows=[GmailInboxDigest],
        activities=[search_gmail_threads, fetch_gmail_thread, fake_summarize],
        task_queue=TEST_TASK_QUEUE,
    ):
        result = await _run_digest(temporal_env, None, DigestInput(query="in:inbox", max_threads=5))
    assert result.matched_threads == 2
    assert result.summarized_threads == 2
    assert result.digest_fr == "Synthèse de test."
    assert [email.thread_id for email in result.emails] == ["t1", "t2"]
    assert all(email.needs_reply for email in result.emails)
    tool_names = [name for name, _ in calls]
    assert tool_names.count("get_thread") == 2


async def test_entrypoint_serves_gmail_digest(monkeypatch):
    discovered_calls: list[str] = []

    def fake_discover(package_name: str):
        discovered_calls.append(package_name)
        return [GmailInboxDigest]

    run_worker_calls: list[Any] = []

    async def fake_run_worker(discovered):
        run_worker_calls.append(discovered)

    monkeypatch.setattr(worker_entrypoint.workflows, "discover_all_workflows_in_package", fake_discover)
    monkeypatch.setattr(worker_entrypoint.workflows, "run_worker", fake_run_worker)

    await worker_entrypoint.main()

    assert discovered_calls == ["worker.workflows"]
    assert len(run_worker_calls) == 1
    assert GmailInboxDigest in run_worker_calls[0]
