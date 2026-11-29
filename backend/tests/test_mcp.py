"""End-to-end test of the MCP server: OAuth sign-in, token exchange, tools, user isolation.

MongoDB is replaced with mongomock-motor and vector search with a keyword match over
the stored chunks, so the test needs no database, Ollama or Groq.

Run from backend/:  python -m pytest tests -q
"""
import base64
import hashlib
import json
import secrets
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

import database.mongodb as mongodb
import mcp_server.server as mcp_server_module
from auth import hash_password
from main import app
from mcp_server import mcp

BASE = "http://localhost:8000"
REDIRECT_URI = "http://localhost:9999/callback"


async def _seed(db):
    now = datetime.now(timezone.utc)
    for n in (1, 2):
        await db.users.insert_one({
            "_id": f"user{n}", "email": f"user{n}@example.com", "name": f"User {n}",
            "hashed_password": hash_password(f"password{n}"), "created_at": now,
        })
        await db.collections.insert_one({
            "_id": f"col{n}", "user_id": f"user{n}", "name": f"Collection {n}",
            "document_count": 1, "created_at": now,
        })
        await db.documents.insert_one({
            "_id": f"doc{n}", "user_id": f"user{n}", "collection_id": f"col{n}",
            "name": f"handbook{n}.pdf", "file_type": "pdf", "file_size": 100,
            "status": "ready", "chunk_count": 3, "created_at": now,
        })
        for i, text in enumerate([
            f"Intro for user {n}.",
            f"User {n} refund policy: refunds within {n * 30} days.",
            f"Closing notes for user {n}.",
        ]):
            await db.chunks.insert_one({
                "_id": f"doc{n}-c{i}", "document_id": f"doc{n}", "collection_id": f"col{n}",
                "user_id": f"user{n}", "content": text, "chunk_index": i, "created_at": now,
            })


def _fake_retrieve(db):
    """Stand-in for embedding + ChromaDB search: keyword match within the given collections."""
    async def retrieve_chunks(collection_ids, question, top_k=5):
        words = {w.lower() for w in question.split()}
        results = []
        async for c in db.chunks.find({"collection_id": {"$in": collection_ids}}):
            hits = sum(w in c["content"].lower() for w in words)
            if hits:
                doc = await db.documents.find_one({"_id": c["document_id"]})
                results.append({
                    "id": c["_id"], "document": c["content"], "distance": 1 / (1 + hits),
                    "metadata": {"document_id": c["document_id"], "document_name": doc["name"],
                                 "collection_id": c["collection_id"], "chunk_index": c["chunk_index"]},
                })
        return sorted(results, key=lambda r: r["distance"])[:top_k]
    return retrieve_chunks


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def _sign_in(client: httpx.AsyncClient, client_id: str, email: str, password: str) -> dict:
    """Run the browser part of the OAuth flow and exchange the code; returns the token response."""
    verifier, challenge = _pkce()
    r = await client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "state": "state-123", "scope": "kb:read",
    })
    assert r.status_code == 302, r.text
    login_url = urlparse(r.headers["location"])
    assert login_url.path == "/oauth/login"
    req = parse_qs(login_url.query)["req"][0]

    r = await client.get("/oauth/login", params={"req": req})
    assert r.status_code == 200 and "Test Client" in r.text
    assert r.headers["x-frame-options"] == "DENY"

    r = await client.post("/oauth/login", data={"req": req, "email": email, "password": "wrong", "action": "allow"})
    assert r.status_code == 401 and "Invalid email or password" in r.text

    r = await client.post("/oauth/login", data={"req": req, "email": email, "password": password, "action": "allow"})
    assert r.status_code == 302, r.text
    callback = urlparse(r.headers["location"])
    params = parse_qs(callback.query)
    assert f"{callback.scheme}://{callback.netloc}{callback.path}" == REDIRECT_URI
    assert params["state"] == ["state-123"]
    code = params["code"][0]

    token_form = {
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
        "client_id": client_id, "code_verifier": verifier,
    }
    r = await client.post("/token", data=token_form)
    assert r.status_code == 200, r.text
    tokens = r.json()

    # Codes are single use
    r = await client.post("/token", data=token_form)
    assert r.status_code == 400

    return tokens


def _parse_mcp(response: httpx.Response) -> dict:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
        raise AssertionError(f"No data in SSE response: {response.text!r}")
    return response.json()


async def _call_tool(client, token, name, arguments):
    r = await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                 "MCP-Protocol-Version": "2025-06-18"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )
    assert r.status_code == 200, r.text
    result = _parse_mcp(r)["result"]
    if result.get("isError"):
        return {"error": result["content"][0]["text"]}
    # Tools return JSON as text content (the format ChatGPT's search/fetch expect)
    return json.loads(result["content"][0]["text"])


@pytest.mark.asyncio
async def test_mcp_oauth_flow_tools_and_isolation(monkeypatch):
    db = AsyncMongoMockClient()["rag_test"]
    monkeypatch.setattr(mongodb, "db", db)
    monkeypatch.setattr(mcp_server_module, "retrieve_chunks", _fake_retrieve(db))
    # `ask` goes through the real process_query; stub only retrieval and the LLM call
    import services.rag_engine as rag_engine
    monkeypatch.setattr(rag_engine, "retrieve_chunks", _fake_retrieve(db))

    async def fake_generate_answer(question, chunks, history, casual=False):
        return f"ANSWER from {len(chunks)} sources"
    monkeypatch.setattr(rag_engine, "generate_answer", fake_generate_answer)
    monkeypatch.setattr(mcp_server_module.settings, "RATE_LIMIT_MCP_ASK_PER_MINUTE", 2)
    await _seed(db)

    async with mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            # Discovery
            r = await client.get("/.well-known/oauth-authorization-server")
            assert r.status_code == 200
            assert r.json()["registration_endpoint"] == f"{BASE}/register"
            r = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert r.status_code == 200 and r.json()["resource"] == f"{BASE}/mcp"

            # Existing API routes still win over the root mount
            r = await client.get("/api/v1/collections")
            assert r.status_code in (401, 403)

            # No token: 401 pointing at the resource metadata
            r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                  headers={"Accept": "application/json, text/event-stream"})
            assert r.status_code == 401
            assert "resource_metadata" in r.headers.get("www-authenticate", "")

            # Dynamic client registration (what Claude and ChatGPT do)
            r = await client.post("/register", json={
                "client_name": "Test Client", "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })
            assert r.status_code == 201, r.text
            client_id = r.json()["client_id"]

            tokens1 = await _sign_in(client, client_id, "user1@example.com", "password1")
            tokens2 = await _sign_in(client, client_id, "user2@example.com", "password2")
            t1, t2 = tokens1["access_token"], tokens2["access_token"]

            # Tools list
            r = await client.post("/mcp", headers={"Authorization": f"Bearer {t1}",
                                                   "Accept": "application/json, text/event-stream"},
                                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = {t["name"] for t in _parse_mcp(r)["result"]["tools"]}
            assert names == {"search", "fetch", "list_collections", "ask"}

            # search only sees the caller's documents
            res = await _call_tool(client, t1, "search", {"query": "refund policy"})
            assert res["results"], res
            assert all(item["title"] == "handbook1.pdf" for item in res["results"])
            top = res["results"][0]
            assert top["id"] == "doc1:1" and "30 days" in top["text"]

            # fetch returns the passage with its neighbours
            doc = await _call_tool(client, t1, "fetch", {"id": "doc1:1"})
            assert doc["title"] == "handbook1.pdf"
            assert "Intro for user 1." in doc["text"] and "Closing notes for user 1." in doc["text"]
            assert doc["metadata"]["chunk_indexes"] == [0, 1, 2]

            # user2 can't fetch user1's document, and doesn't see it in search
            denied = await _call_tool(client, t2, "fetch", {"id": "doc1:1"})
            assert "error" in denied
            res2 = await _call_tool(client, t2, "search", {"query": "refund policy"})
            assert all(item["title"] == "handbook2.pdf" for item in res2["results"])

            cols = await _call_tool(client, t1, "list_collections", {})
            assert [c["id"] for c in cols["collections"]] == ["col1"]

            # ask: cited answer, short queries aren't treated as small talk, no web chat history
            answer = await _call_tool(client, t1, "ask", {"question": "refund"})
            assert answer["answer"].startswith("ANSWER from")
            assert answer["sources"][0]["number"] == 1
            assert answer["sources"][0]["title"] == "handbook1.pdf"
            assert answer["sources"][0]["id"] == "doc1:1"
            assert await db.conversations.count_documents({}) == 0
            # user1 can't target user2's collection
            other = await _call_tool(client, t1, "ask", {"question": "refund policy", "collection_ids": ["col2"]})
            assert other["sources"] == []
            # per-user rate limit (2/min in this test)
            limited = await _call_tool(client, t1, "ask", {"question": "refund policy"})
            assert "Rate limit" in limited["error"]

            # Refresh token rotation
            form = {"grant_type": "refresh_token", "refresh_token": tokens1["refresh_token"], "client_id": client_id}
            r = await client.post("/token", data=form)
            assert r.status_code == 200, r.text
            new_access = r.json()["access_token"]
            r = await client.post("/token", data=form)
            assert r.status_code == 400  # old refresh token no longer works
            assert "results" in await _call_tool(client, new_access, "search", {"query": "refund"})

            # Revocation
            # (mcp 1.30 requires the client_secret field even for public clients, so send it empty)
            r = await client.post("/revoke", data={"token": new_access, "client_id": client_id, "client_secret": ""})
            assert r.status_code == 200, r.text
            r = await client.post("/mcp", headers={"Authorization": f"Bearer {new_access}",
                                                   "Accept": "application/json, text/event-stream"},
                                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 401


@pytest.mark.asyncio
async def test_rag_engine_ignores_collections_the_user_does_not_own(monkeypatch):
    from services.rag_engine import resolve_collection_ids

    db = AsyncMongoMockClient()["rag_test_2"]
    monkeypatch.setattr(mongodb, "db", db)
    await _seed(db)
    assert await resolve_collection_ids("user1") == ["col1"]
    assert await resolve_collection_ids("user1", ["col1", "col2"]) == ["col1"]
    assert await resolve_collection_ids("user1", ["col2"]) == []
