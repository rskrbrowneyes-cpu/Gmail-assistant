from __future__ import annotations

import datetime as dt
import json
from typing import Any

import mistralai.workflows as workflows
import pydantic
import structlog
from mistralai.workflows import Depends
from mistralai.workflows.plugins.mistralai import (
    ChatCompletionRequest,
    SystemMessage,
    UserMessage,
    chat_parse_to_model,
)
from mistralai.workflows.plugins.mistralai.connectors import (
    ConnectorClient,
    connector,
    uses_connectors,
)

logger = structlog.get_logger(__name__)

gmail = connector("gmail")

DIGEST_SYSTEM_PROMPT = (
    "Tu es l'assistant email personnel de l'utilisateur. Sa boîte Gmail est en "
    "espagnol et il correspond en espagnol et en français. Voici une liste de "
    "conversations Gmail en JSON. Pour chacune, renvoie : thread_id, sender, "
    "subject repris tel quel ; language = code ISO 639-1 de la langue de "
    "l'email ; summary en 1-2 phrases DANS LA LANGUE D'ORIGINE ; "
    "needs_reply=true si une réponse ou action est attendue. digest_fr : "
    "synthèse globale EN FRANÇAIS, liste priorisée, signale les emails "
    "attendant une réponse ou une action, ignore le bruit (notifications, "
    "newsletters). Liste vide -> digest_fr l'indique. Base-toi uniquement sur "
    "le contenu fourni."
)


class DigestInput(pydantic.BaseModel):
    query: str = "in:inbox is:unread"
    max_threads: int = pydantic.Field(15, ge=1, le=50)
    max_body_chars: int = pydantic.Field(3000, ge=200, le=20000)


class ThreadDigest(pydantic.BaseModel):
    thread_id: str
    sender: str
    subject: str
    language: str
    summary: str
    needs_reply: bool


class DigestOutput(pydantic.BaseModel):
    matched_threads: int
    summarized_threads: int
    digest_fr: str
    emails: list[ThreadDigest]


def _extract_tool_json(result: Any) -> dict[str, Any]:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        try:
            text = result["content"][0]["text"]
            parsed = json.loads(text)
        except (IndexError, KeyError, TypeError, ValueError):
            raise ValueError("Réponse du connecteur Gmail illisible.")
        if not isinstance(parsed, dict):
            raise ValueError("Réponse du connecteur Gmail inattendue.")
        return parsed
    if isinstance(result, dict):
        return result
    raise ValueError("Réponse du connecteur Gmail illisible.")


def _clean_text(text: Any, max_chars: int = 100_000) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:max_chars]


def _thread_ids(search_result: dict[str, Any]) -> list[str]:
    threads = search_result.get("threads")
    if not isinstance(threads, list):
        return []
    return [t["id"] for t in threads if isinstance(t, dict) and t.get("id")]


def _compact_thread(thread: dict[str, Any], max_body_chars: int) -> dict[str, Any]:
    messages = thread.get("messages") if isinstance(thread.get("messages"), list) else []
    messages = [m for m in messages if isinstance(m, dict)]
    first = messages[0] if messages else {}
    last = messages[-1] if messages else {}
    body = _clean_text(last.get("plaintextBody") or last.get("snippet") or first.get("snippet"))
    return {
        "thread_id": thread.get("id", ""),
        "sender": _clean_text(first.get("sender"), 500),
        "subject": _clean_text(first.get("subject"), 500),
        "date": _clean_text(last.get("date") or first.get("date"), 100),
        "recipients": _clean_text(first.get("toRecipients"), 500),
        "message_count": len(messages),
        "body": body[:max_body_chars],
    }


@workflows.activity(start_to_close_timeout=dt.timedelta(seconds=60))
async def search_gmail_threads(
    query: str,
    page_size: int,
    client: ConnectorClient = Depends(gmail),
) -> dict[str, Any]:
    result = await client.call_tool("search_threads", {"query": query, "pageSize": page_size})
    return _extract_tool_json(result)


@workflows.activity(start_to_close_timeout=dt.timedelta(seconds=60))
async def fetch_gmail_thread(
    thread_id: str,
    client: ConnectorClient = Depends(gmail),
) -> dict[str, Any]:
    result = await client.call_tool(
        "get_thread",
        {"threadId": thread_id, "messageFormat": "FULL_CONTENT"},
    )
    return _extract_tool_json(result)


@workflows.activity(
    name="gmail-summarize",
    start_to_close_timeout=dt.timedelta(seconds=180),
)
async def summarize_emails(payload: list[dict[str, Any]]) -> DigestOutput:
    request = ChatCompletionRequest(
        model="mistral-medium-latest",
        messages=[
            SystemMessage(content=DIGEST_SYSTEM_PROMPT),
            UserMessage(content=json.dumps(payload, ensure_ascii=False)),
        ],
        temperature=0.2,
    )
    return await chat_parse_to_model(DigestOutput, request)


@workflows.workflow.define(name="gmail_inbox_digest", on_behalf_of=True)
@uses_connectors(gmail)
class GmailInboxDigest:
    @workflows.workflow.entrypoint
    async def run(self, digest_input: DigestInput) -> DigestOutput:
        search = await search_gmail_threads(digest_input.query, page_size=digest_input.max_threads)
        thread_ids = _thread_ids(search)[: digest_input.max_threads]
        if not thread_ids:
            return DigestOutput(
                matched_threads=0,
                summarized_threads=0,
                digest_fr=f"Aucun email ne correspond à la requête « {digest_input.query} ».",
                emails=[],
            )
        payload: list[dict[str, Any]] = []
        for thread_id in thread_ids:
            thread = await fetch_gmail_thread(thread_id)
            payload.append(_compact_thread(thread, digest_input.max_body_chars))
        digest = await summarize_emails(payload)
        digest.matched_threads = len(thread_ids)
        digest.summarized_threads = len(payload)
        return digest
