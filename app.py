#!/usr/bin/env python3
"""Ghost publish endpoint — self-hosted replacement for Zapier.

Receives a finished post (title, slug, mobiledoc, tags, excerpt) and
creates it on one of the two Ghost sites via the Ghost Admin API,
signing the request with that site's Admin API key — the one job
Zapier used to do (Ghost Admin API JWT signing, server-side).

Sites (base URLs configurable, defaults are the live domains):
  en: https://digest.quantmarketsresearch.com
  it: https://digest.quantmarketsresearch.com/it

Auth:  Authorization: Bearer <PUBLISH_SECRET>
Config: strictly from env — no defaults for keys or the secret.
        Missing GHOST_*_ADMIN_KEY or PUBLISH_SECRET fails loudly
        at startup instead of publishing into the void.

Run:    uvicorn app:app --host 0.0.0.0 --port $PORT
"""
import hmac
import json
import logging
import os
import re
import sys
import time
from typing import List, Optional

import httpx
import jwt
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("ghost-publish")

REQUIRED_ENV = [
    "GHOST_EN_URL",
    "GHOST_EN_ADMIN_KEY",
    "GHOST_IT_URL",
    "GHOST_IT_ADMIN_KEY",
    "PUBLISH_SECRET",
]
_missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
if _missing:
    sys.exit(
        "ghost-publish: missing required env vars: "
        + ", ".join(_missing)
        + " (see .env.example)"
    )

SITES = {
    "en": {
        "url": os.environ["GHOST_EN_URL"].rstrip("/"),
        "admin_key": os.environ["GHOST_EN_ADMIN_KEY"],
    },
    "it": {
        "url": os.environ["GHOST_IT_URL"].rstrip("/"),
        "admin_key": os.environ["GHOST_IT_ADMIN_KEY"],
    },
}
PUBLISH_SECRET = os.environ["PUBLISH_SECRET"]
PORT = int(os.environ.get("PORT", "8000"))

app = FastAPI(title="ghost-publish", version="1.0.0")


class PublishRequest(BaseModel):
    site: str
    title: str
    slug: str
    status: str = "published"
    tags: List[str] = []
    authors: List[str] = []
    mobiledoc: str
    custom_excerpt: Optional[str] = None

    @field_validator("site")
    @classmethod
    def _site_must_be_known(cls, v: str) -> str:
        if v not in SITES:
            raise ValueError("site must be 'en' or 'it'")
        return v

    @field_validator("status")
    @classmethod
    def _status_must_be_known(cls, v: str) -> str:
        if v not in ("published", "draft"):
            raise ValueError("status must be 'published' or 'draft'")
        return v

    @field_validator("title", "slug", "mobiledoc")
    @classmethod
    def _must_not_be_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("must not be blank")
        return v

    @field_validator("tags", "authors")
    @classmethod
    def _items_must_be_strings(cls, v: List[str]) -> List[str]:
        if not all(isinstance(x, str) and x.strip() for x in v):
            raise ValueError("tags/authors must be non-empty strings")
        return v


_ID_RE = re.compile(r"^[0-9a-f]{24}$")


def _ghost_authors(authors: List[str]) -> List[dict]:
    """Map author strings to Ghost Admin API author objects.

    Ghost identifies authors by id or email, never by name: sending
    {"name": "marketsresearchlabs"} fails validation with
    "Validation error, cannot save post". A 24-hex string is an
    author id, a string with "@" is an email, anything else is
    treated as the author slug.
    """
    out = []
    for a in authors:
        if _ID_RE.match(a):
            out.append({"id": a})
        elif "@" in a:
            out.append({"email": a})
        else:
            out.append({"slug": a})
    return out


def _ghost_jwt(admin_key: str) -> str:
    """Sign a Ghost Admin API JWT (HS256) from an 'id:secret' key.

    Ghost's rule: header kid = id, payload aud = "/admin/",
    5-minute expiry, signed with the hex-decoded secret bytes.
    """
    key_id, secret_hex = admin_key.split(":", 1)
    secret = bytes.fromhex(secret_hex)
    now = int(time.time())
    payload = {"iat": now, "exp": now + 300, "aud": "/admin/"}
    return jwt.encode(
        payload,
        secret,
        algorithm="HS256",
        headers={"kid": key_id, "typ": "JWT"},
    )


def _check_bearer(authorization: Optional[str]) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing Bearer token")
    token = authorization[len("Bearer "):]
    if not hmac.compare_digest(token, PUBLISH_SECRET):
        raise HTTPException(status_code=401, detail="invalid Bearer token")


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/publish")
def publish(req: PublishRequest, authorization: Optional[str] = Header(None)):
    _check_bearer(authorization)
    site = SITES[req.site]
    token = _ghost_jwt(site["admin_key"])
    url = f"{site['url']}/ghost/api/admin/posts/"
    post = {
        "title": req.title,
        "slug": req.slug,
        "status": req.status,
        "mobiledoc": req.mobiledoc,
        "tags": [{"name": t} for t in req.tags],
    }
    # Authors are sent only when given: an empty list fails Ghost
    # validation (a post needs at least one author), while omitting
    # the key lets Ghost default to the owner staff user.
    authors = _ghost_authors(req.authors)
    if authors:
        post["authors"] = authors
    if req.custom_excerpt is not None:
        post["custom_excerpt"] = req.custom_excerpt
    log.info(
        "publish site=%s slug=%s title=%r status=%s",
        req.site, req.slug, req.title, req.status,
    )
    try:
        # trust_env=False on purpose: the Ghost Admin JWT and the post
        # content must go direct to Ghost, never via any proxy picked
        # up from the process environment (and a broken proxy URL in
        # the env must not be able to break publishing at all).
        with httpx.Client(trust_env=False, timeout=30) as client:
            resp = client.post(
                url,
                headers={
                    "Authorization": f"Ghost {token}",
                    "Content-Type": "application/json",
                },
                json={"posts": [post]},
            )
    except httpx.RequestError as exc:
        log.error("ghost request failed site=%s slug=%s: %s",
                  req.site, req.slug, exc)
        raise HTTPException(status_code=502, detail=f"Ghost unreachable: {exc}")
    if resp.status_code not in (200, 201):
        detail = _ghost_error_detail(resp)
        log.error("ghost error site=%s slug=%s http=%s: %s",
                  req.site, req.slug, resp.status_code, detail)
        raise HTTPException(status_code=502, detail=detail)
    created = resp.json().get("posts", [{}])[0]
    log.info("published site=%s slug=%s id=%s url=%s",
             req.site, req.slug, created.get("id"), created.get("url"))
    return {
        "id": created.get("id"),
        "url": created.get("url"),
        "slug": created.get("slug"),
        "title": created.get("title"),
        "status": created.get("status"),
    }


def _ghost_error_detail(resp: httpx.Response) -> str:
    """Best-effort extraction of Ghost's error message."""
    try:
        errors = resp.json().get("errors", [])
        if errors:
            e = errors[0]
            parts = [str(e.get("message") or e)]
            if e.get("context"):
                parts.append("context: " + str(e["context"]))
            if e.get("property"):
                parts.append("property: " + str(e["property"]))
            return "; ".join(parts)[:500]
    except (ValueError, AttributeError):
        pass
    text = resp.text.strip()
    return text[:500] if text else f"Ghost returned HTTP {resp.status_code}"


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    # Bad input (missing/blank fields, unknown site) is a 400, not
    # FastAPI's default 422 — the publish scripts treat any 4xx as
    # "do not retry, fix the caller".
    return JSONResponse(status_code=400, content={"detail": "invalid request"})


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "internal error"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
