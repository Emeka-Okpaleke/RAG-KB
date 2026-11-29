"""Sign-in and consent page for the MCP OAuth flow.

/authorize (served by the MCP SDK) redirects here with ?req=<pending request id>.
The user signs in with their RAG-KB email and password; we then redirect back to the
AI client (Claude, ChatGPT, ...) with an authorization code.
"""
from html import escape

from fastapi import APIRouter, Form, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp.server.auth.provider import construct_redirect_uri

from auth import verify_password
from database import get_db
from .oauth_provider import complete_pending_authorization, get_pending_authorization, _hash

router = APIRouter(prefix="/oauth", tags=["MCP OAuth"], include_in_schema=False)

# Never let the sign-in page be framed by another site (clickjacking).
_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect to RAG Knowledge Base</title>
<style>
  :root {{ color-scheme: light dark; --accent: #6366f1; }}
  body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; min-height: 100vh;
         display: grid; place-items: center; background: Canvas; color: CanvasText; }}
  main {{ width: min(380px, 92vw); padding: 2rem; border: 1px solid color-mix(in srgb, CanvasText 15%, transparent);
         border-radius: 14px; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .5rem; }}
  p {{ margin: 0 0 1.25rem; line-height: 1.45; opacity: .85; }}
  label {{ display: block; font-size: .85rem; margin: .75rem 0 .3rem; }}
  input {{ width: 100%; box-sizing: border-box; padding: .6rem .7rem; border-radius: 8px; font: inherit;
          border: 1px solid color-mix(in srgb, CanvasText 25%, transparent); background: Canvas; color: CanvasText; }}
  .row {{ display: flex; gap: .6rem; margin-top: 1.4rem; }}
  button {{ flex: 1; padding: .65rem; border-radius: 8px; font: inherit; cursor: pointer; border: 0; }}
  .primary {{ background: var(--accent); color: white; }}
  .secondary {{ background: transparent; color: inherit;
               border: 1px solid color-mix(in srgb, CanvasText 25%, transparent); }}
  .error {{ color: #dc2626; font-size: .9rem; margin: 0 0 1rem; opacity: 1; }}
</style></head>
<body><main>
  <h1>Connect {client} to your knowledge base</h1>
  <p><strong>{client}</strong> is asking for <strong>read-only</strong> access to search your
     RAG Knowledge Base documents and answer questions from them. Sign in to allow it.</p>
  {error}
  <form method="post" action="/oauth/login">
    <input type="hidden" name="req" value="{req}">
    <label for="email">Email</label>
    <input id="email" name="email" type="email" autocomplete="username" required value="{email}">
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    <div class="row">
      <button class="secondary" type="submit" name="action" value="deny" formnovalidate>Cancel</button>
      <button class="primary" type="submit" name="action" value="allow">Sign in and allow</button>
    </div>
  </form>
</main></body></html>"""

_EXPIRED = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Link expired</title></head>
<body style="font-family:system-ui;max-width:32rem;margin:4rem auto;padding:0 1rem">
<h1>This sign-in link has expired</h1>
<p>Go back to Claude or ChatGPT and click Connect again.</p></body></html>"""


def _render(req: str, client: str, email: str = "", error: str = "", status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        _PAGE.format(
            client=escape(client),
            req=escape(req),
            email=escape(email),
            error=f'<p class="error">{escape(error)}</p>' if error else "",
        ),
        status_code=status_code,
        headers=_SECURITY_HEADERS,
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(req: str = Query(...)):
    pending = await get_pending_authorization(req)
    if not pending:
        return HTMLResponse(_EXPIRED, status_code=400, headers=_SECURITY_HEADERS)
    return _render(req, pending["client_name"])


@router.post("/login")
async def login_submit(
    req: str = Form(...),
    action: str = Form("allow"),
    email: str = Form(""),
    password: str = Form(""),
):
    pending = await get_pending_authorization(req)
    if not pending:
        return HTMLResponse(_EXPIRED, status_code=400, headers=_SECURITY_HEADERS)

    if action == "deny":
        await get_db().oauth_pending.delete_one({"_id": _hash(req)})
        url = construct_redirect_uri(
            pending["redirect_uri"], error="access_denied", state=pending.get("state")
        )
        return RedirectResponse(url, status_code=302, headers=_SECURITY_HEADERS)

    # Same lookup as /api/v1/auth/login
    user = await get_db().users.find_one({"email": email.strip()})
    if not user or not verify_password(password, user["hashed_password"]):
        return _render(req, pending["client_name"], email=email,
                       error="Invalid email or password.", status_code=401)

    result = await complete_pending_authorization(req, user["_id"])
    if not result:
        return HTMLResponse(_EXPIRED, status_code=400, headers=_SECURITY_HEADERS)

    url = construct_redirect_uri(result["redirect_uri"], code=result["code"], state=result["state"])
    return RedirectResponse(url, status_code=302, headers=_SECURITY_HEADERS)
