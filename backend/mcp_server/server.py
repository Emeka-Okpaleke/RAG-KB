"""MCP server exposing a user's RAG Knowledge Base to Claude, ChatGPT and other MCP clients.

Tools:
- search(query)           ChatGPT-compatible search: ranked chunks with ids, titles, urls
- fetch(id)               full text of a search result (the chunk plus its neighbours)
- list_collections()      the user's collections
- ask(question, ...)      the full RAG pipeline: an answer with numbered citations

Every tool runs as the RAG-KB user who signed in during the OAuth flow, and only
sees that user's collections and documents.
"""
import time
from collections import defaultdict, deque
from typing import Optional

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from config import settings
from database import get_db
from models import QueryRequest
from services.rag_engine import process_query, resolve_collection_ids, retrieve_chunks
from .oauth_provider import RESOURCE_URL, SCOPE, MongoOAuthProvider

MAX_FETCH_CHARS = 20_000
SEARCH_TOP_K = 8

_base_url = settings.PUBLIC_BASE_URL.rstrip("/")
provider = MongoOAuthProvider()

mcp = FastMCP(
    "RAG Knowledge Base",
    instructions=(
        "Searches the signed-in user's RAG Knowledge Base: documents they uploaded "
        "(PDF, DOCX, TXT, Markdown) organised into collections. Use `search` to find "
        "relevant passages and `fetch` to read one in full, then answer and cite the "
        "document names. Use `ask` when you want the knowledge base's own cited answer."
    ),
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=_base_url,
        resource_server_url=RESOURCE_URL,
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
    ),
    streamable_http_path="/mcp",
    stateless_http=True,
    # The SDK turns on DNS-rebinding protection (localhost-only Host header) by default,
    # which would reject requests to the deployed domain. Auth protects this server instead.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)


async def _current_user_id() -> str:
    token = get_access_token()
    if token is None:
        raise PermissionError("Not signed in")
    user_id = getattr(token, "user_id", None)
    if user_id is None:  # SDK handed back a plain AccessToken: look it up again
        loaded = await provider.load_access_token(token.token)
        if loaded is None:
            raise PermissionError("Access token expired or revoked")
        user_id = loaded.user_id
    return user_id


def _doc_url(document_id: str) -> str:
    base = (settings.FRONTEND_URL or _base_url).rstrip("/")
    return f"{base}/?document={document_id}"


def _result_id(document_id: str, chunk_index: int) -> str:
    return f"{document_id}:{chunk_index}"


@mcp.tool(annotations=READ_ONLY)
async def search(query: str) -> dict:
    """Search the user's knowledge base for passages relevant to a query.

    Returns ranked results. Each has an `id` to pass to `fetch` for the full text,
    the document `title`, a `url` and a short `text` snippet.
    """
    user_id = await _current_user_id()
    collection_ids = await resolve_collection_ids(user_id)
    chunks = await retrieve_chunks(collection_ids, query, top_k=SEARCH_TOP_K)
    results = []
    for chunk in chunks:
        meta = chunk.get("metadata", {})
        document_id = meta.get("document_id", "")
        results.append({
            "id": _result_id(document_id, meta.get("chunk_index", 0)),
            "title": meta.get("document_name", "Unknown"),
            "url": _doc_url(document_id),
            "text": chunk["document"][:300],
            "relevance_score": round(1 - chunk.get("distance", 0), 4),
        })
    return {"results": results}


@mcp.tool(annotations=READ_ONLY)
async def fetch(id: str) -> dict:
    """Get the full text of a search result.

    `id` is a result id from `search` ("<document_id>:<chunk_index>"), which returns that
    passage with the passages before and after it. A bare document id returns the
    document's text from the start (up to 20,000 characters).
    """
    user_id = await _current_user_id()
    document_id, _, index_part = id.partition(":")
    db = get_db()
    document = await db.documents.find_one({"_id": document_id, "user_id": user_id})
    if not document:
        raise ValueError(f"No document with id {document_id!r} in your knowledge base")

    query: dict = {"document_id": document_id}
    if index_part:
        try:
            chunk_index = int(index_part)
        except ValueError:
            raise ValueError(f"Invalid result id {id!r}")
        query["chunk_index"] = {"$gte": chunk_index - 1, "$lte": chunk_index + 1}

    chunks = await db.chunks.find(query).sort("chunk_index", 1).to_list(length=500)
    parts, total = [], 0
    for chunk in chunks:
        if total + len(chunk["content"]) > MAX_FETCH_CHARS:
            break
        parts.append(chunk["content"])
        total += len(chunk["content"])

    return {
        "id": id,
        "title": document["name"],
        "text": "\n\n".join(parts),
        "url": _doc_url(document_id),
        "metadata": {
            "document_id": document_id,
            "collection_id": document["collection_id"],
            "file_type": document.get("file_type"),
            "chunk_indexes": [c["chunk_index"] for c in chunks[: len(parts)]],
            "total_chunks": document.get("chunk_count", 0),
        },
    }


@mcp.tool(annotations=READ_ONLY)
async def list_collections() -> dict:
    """List the user's document collections, with ids and document counts."""
    user_id = await _current_user_id()
    collections = await get_db().collections.find({"user_id": user_id}).sort("created_at", -1).to_list(length=100)
    return {
        "collections": [
            {
                "id": c["_id"],
                "name": c["name"],
                "description": c.get("description"),
                "document_count": c.get("document_count", 0),
            }
            for c in collections
        ]
    }


# Per-user limit for `ask`, which calls the LLM (Groq/Ollama) and spends quota.
_ask_calls: dict[str, deque] = defaultdict(deque)


def _check_ask_rate_limit(user_id: str) -> None:
    now = time.time()
    calls = _ask_calls[user_id]
    while calls and calls[0] < now - 60:
        calls.popleft()
    limit = settings.RATE_LIMIT_MCP_ASK_PER_MINUTE
    if len(calls) >= limit:
        raise RuntimeError(
            f"Rate limit: `ask` is limited to {limit} calls per minute. "
            "Use `search` and `fetch` instead, or try again shortly."
        )
    calls.append(now)


@mcp.tool(annotations=READ_ONLY)
async def ask(question: str, collection_ids: Optional[list[str]] = None, top_k: int = 5) -> dict:
    """Ask the knowledge base a question and get its own answer with numbered citations.

    Optionally limit the search to some collections (ids from `list_collections`).
    `top_k` (1-20) is how many passages the answer is based on.
    """
    user_id = await _current_user_id()
    _check_ask_rate_limit(user_id)
    request = QueryRequest(question=question, collection_ids=collection_ids, top_k=max(1, min(top_k, 20)))
    response = await process_query(user_id, request, save_conversation=False)
    return {
        "answer": response.answer,
        "sources": [
            {
                "number": i,
                "id": _result_id(s.document_id, s.chunk_index),
                "title": s.document_name,
                "url": _doc_url(s.document_id),
                "chunk_index": s.chunk_index,
                "relevance_score": s.relevance_score,
                "excerpt": s.content,
            }
            for i, s in enumerate(response.sources, 1)
        ],
    }
