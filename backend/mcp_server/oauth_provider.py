"""OAuth 2.1 authorization server for the MCP endpoint, backed by MongoDB.

The MCP SDK serves the protocol endpoints (/.well-known/*, /register, /authorize,
/token, /revoke) and calls this provider for storage. The user signs in on our own
page (see login_routes.py), which turns a pending authorization request into a code.

Codes and tokens are random opaque strings; only their SHA-256 hashes are stored.
"""
import hashlib
import secrets
import time
from datetime import datetime, timezone
from typing import Optional

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from config import settings
from database import get_db

SCOPE = "kb:read"
# Every token this server issues is for its own MCP endpoint (RFC 8707 resource indicator).
RESOURCE_URL = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/mcp"
AUTH_CODE_TTL_SECONDS = 5 * 60
PENDING_REQUEST_TTL_SECONDS = 10 * 60


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _expiry(seconds: int) -> tuple[int, datetime]:
    """Epoch seconds (what the SDK compares against) and a datetime (for Mongo TTL indexes)."""
    epoch = int(time.time()) + seconds
    return epoch, datetime.fromtimestamp(epoch, tz=timezone.utc)


# The SDK passes these objects back to us and exposes the access token to tools via
# get_access_token(), so they carry the RAG-KB user id.
class KBAuthorizationCode(AuthorizationCode):
    user_id: str


class KBRefreshToken(RefreshToken):
    user_id: str


class KBAccessToken(AccessToken):
    user_id: str


class MongoOAuthProvider(
    OAuthAuthorizationServerProvider[KBAuthorizationCode, KBRefreshToken, KBAccessToken]
):
    # ---- Clients (dynamic client registration) ----

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        doc = await get_db().oauth_clients.find_one({"_id": client_id})
        if not doc:
            return None
        doc.pop("_id", None)
        doc.pop("created_at", None)
        return OAuthClientInformationFull.model_validate(doc)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        data = client_info.model_dump(mode="json", exclude_none=True)
        await get_db().oauth_clients.insert_one(
            {"_id": client_info.client_id, **data, "created_at": datetime.now(timezone.utc)}
        )

    # ---- Authorization ----

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request and send the user to our sign-in page."""
        request_id = secrets.token_urlsafe(32)
        expires_at, expires_dt = _expiry(PENDING_REQUEST_TTL_SECONDS)
        await get_db().oauth_pending.insert_one({
            "_id": _hash(request_id),
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [SCOPE],
            "resource": params.resource,
            "expires_at": expires_at,
            "expires_dt": expires_dt,
        })
        return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/oauth/login?req={request_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[KBAuthorizationCode]:
        doc = await get_db().oauth_codes.find_one(
            {"_id": _hash(authorization_code), "client_id": client.client_id}
        )
        if not doc:
            return None
        return KBAuthorizationCode(
            code=authorization_code,
            client_id=doc["client_id"],
            user_id=doc["user_id"],
            scopes=doc["scopes"],
            expires_at=doc["expires_at"],
            code_challenge=doc["code_challenge"],
            redirect_uri=doc["redirect_uri"],
            redirect_uri_provided_explicitly=doc["redirect_uri_provided_explicitly"],
            resource=doc.get("resource"),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: KBAuthorizationCode
    ) -> OAuthToken:
        # Codes are single use: delete first, and refuse if someone else already did.
        result = await get_db().oauth_codes.delete_one({"_id": _hash(authorization_code.code)})
        if result.deleted_count == 0:
            raise ValueError("Authorization code already used")
        return await self._issue_tokens(
            client.client_id, authorization_code.user_id, authorization_code.scopes
        )

    # ---- Tokens ----

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[KBRefreshToken]:
        doc = await get_db().oauth_tokens.find_one({
            "_id": _hash(refresh_token), "kind": "refresh", "client_id": client.client_id,
        })
        if not doc or doc["expires_at"] < time.time():
            return None
        return KBRefreshToken(
            token=refresh_token, client_id=doc["client_id"], user_id=doc["user_id"],
            scopes=doc["scopes"], expires_at=doc["expires_at"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: KBRefreshToken, scopes: list[str]
    ) -> OAuthToken:
        # Rotate: the old refresh token stops working.
        result = await get_db().oauth_tokens.delete_one({"_id": _hash(refresh_token.token)})
        if result.deleted_count == 0:
            raise ValueError("Refresh token already used")
        return await self._issue_tokens(
            client.client_id, refresh_token.user_id, scopes or refresh_token.scopes
        )

    async def load_access_token(self, token: str) -> Optional[KBAccessToken]:
        doc = await get_db().oauth_tokens.find_one({"_id": _hash(token), "kind": "access"})
        if not doc or doc["expires_at"] < time.time():
            return None
        return KBAccessToken(
            token=token, client_id=doc["client_id"], user_id=doc["user_id"],
            scopes=doc["scopes"], expires_at=doc["expires_at"], resource=doc.get("resource"),
        )

    async def revoke_token(self, token: KBAccessToken | KBRefreshToken) -> None:
        await get_db().oauth_tokens.delete_one({"_id": _hash(token.token)})

    async def _issue_tokens(self, client_id: str, user_id: str, scopes: list[str]) -> OAuthToken:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        access_seconds = settings.OAUTH_ACCESS_TOKEN_MINUTES * 60
        access_exp, access_dt = _expiry(access_seconds)
        refresh_exp, refresh_dt = _expiry(settings.OAUTH_REFRESH_TOKEN_DAYS * 86400)
        common = {"client_id": client_id, "user_id": user_id, "scopes": scopes, "resource": RESOURCE_URL}
        await get_db().oauth_tokens.insert_many([
            {"_id": _hash(access_token), "kind": "access", **common,
             "expires_at": access_exp, "expires_dt": access_dt},
            {"_id": _hash(refresh_token), "kind": "refresh", **common,
             "expires_at": refresh_exp, "expires_dt": refresh_dt},
        ])
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=access_seconds,
            scope=" ".join(scopes),
            refresh_token=refresh_token,
        )


async def complete_pending_authorization(request_id: str, user_id: str) -> Optional[dict]:
    """Turn a pending request into an auth code once the user has signed in.

    Returns {"redirect_uri", "code", "state"} or None if the request is unknown or expired.
    The pending request is consumed.
    """
    db = get_db()
    pending = await db.oauth_pending.find_one_and_delete({"_id": _hash(request_id)})
    if not pending or pending["expires_at"] < time.time():
        return None
    code = secrets.token_urlsafe(32)
    expires_at, expires_dt = _expiry(AUTH_CODE_TTL_SECONDS)
    await db.oauth_codes.insert_one({
        "_id": _hash(code),
        "client_id": pending["client_id"],
        "user_id": user_id,
        "scopes": pending["scopes"],
        "code_challenge": pending["code_challenge"],
        "redirect_uri": pending["redirect_uri"],
        "redirect_uri_provided_explicitly": pending["redirect_uri_provided_explicitly"],
        "resource": pending.get("resource"),
        "expires_at": expires_at,
        "expires_dt": expires_dt,
    })
    return {"redirect_uri": pending["redirect_uri"], "code": code, "state": pending.get("state")}


async def get_pending_authorization(request_id: str) -> Optional[dict]:
    pending = await get_db().oauth_pending.find_one({"_id": _hash(request_id)})
    if not pending or pending["expires_at"] < time.time():
        return None
    return pending
