#!/usr/bin/env python3
"""End-to-end test for ghost-publish against a fake Ghost server.

No real Ghost, no Docker, no network beyond localhost needed.

What it checks:
  1. GET /health -> 200 {"ok": true}
  2. POST /publish without / with a wrong Bearer token -> 401
  3. POST /publish with missing fields -> 400
  4. POST /publish (EN) -> 200 with the post id+url, and the fake
     Ghost saw a valid Admin API JWT (HS256, right kid, aud
     "/admin/", 5-minute expiry) plus the exact payload shape:
     mobiledoc stays a string, tags are [{"name": ...}], authors are
     [{"id"|"email"|"slug": ...}] (a plain name is never sent: Ghost
     rejects {"name": ...} with "Validation error, cannot save post").
  5. POST /publish (IT) -> same, against the /it/ base path.
  6. Ghost returning an error -> the endpoint returns 502 carrying
     Ghost's message.
  7. status="draft" is forwarded to Ghost as a draft; any other
     status value -> 400.

Run from this directory with the service dependencies installed:
    pip install -r requirements.txt
    python test_mock.py
Prints PASS/FAIL per check; exit code 0 only if all pass.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt

HERE = Path(__file__).resolve().parent

# --- Test credentials (NOT real — hex id/secret, same shape as Ghost) ---
TEST_KEY_ID = "6759c3b2e8f1a2b3c4d5e6f7a"
TEST_KEY_SECRET = "aa" * 32  # 64 hex chars
TEST_ADMIN_KEY = f"{TEST_KEY_ID}:{TEST_KEY_SECRET}"
TEST_PUBLISH_SECRET = "test-publish-secret-not-real"

# What the fake Ghost returns as the created post.
FAKE_POST_ID = "mock-post-id-123"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeGhostState:
    def __init__(self):
        self.requests = []  # (path, auth_header, body_dict)
        self.jwt_errors = []
        self.payload_errors = []


STATE = FakeGhostState()


class FakeGhostHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output clean
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        STATE.requests.append((self.path, self.headers.get("Authorization"), body))
        if not self.path.endswith("/ghost/api/admin/posts/"):
            self._send(404, {"errors": [{"message": "not found"}]})
            return
        # --- validate the Ghost Admin JWT ---
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Ghost "):
            STATE.jwt_errors.append("missing 'Ghost ' Authorization")
            self._send(401, {"errors": [{"message": "unauthorized"}]})
            return
        token = auth[len("Ghost "):]
        try:
            header = jwt.get_unverified_header(token)
            payload = jwt.decode(
                token,
                bytes.fromhex(TEST_KEY_SECRET),
                algorithms=["HS256"],
                audience="/admin/",
                options={"require": ["exp", "iat", "aud"]},
            )
        except Exception as exc:  # invalid signature / expired / bad aud
            STATE.jwt_errors.append(f"JWT rejected: {exc}")
            self._send(401, {"errors": [{"message": "bad token"}]})
            return
        if header.get("kid") != TEST_KEY_ID:
            STATE.jwt_errors.append(f"wrong kid: {header.get('kid')}")
        if header.get("alg") != "HS256":
            STATE.jwt_errors.append(f"wrong alg: {header.get('alg')}")
        if payload.get("exp", 0) - payload.get("iat", 0) != 300:
            STATE.jwt_errors.append("expiry is not iat+300")
        if abs(payload.get("iat", 0) - int(time.time())) > 120:
            STATE.jwt_errors.append("iat is not recent")
        # --- validate the posts payload shape ---
        posts = (body or {}).get("posts") if isinstance(body, dict) else None
        if not posts or len(posts) != 1:
            STATE.payload_errors.append("body is not {posts: [one post]}")
            self._send(422, {"errors": [{"message": "bad posts"}]})
            return
        post = posts[0]
        if not isinstance(post.get("mobiledoc"), str):
            STATE.payload_errors.append("mobiledoc is not a string")
        if not isinstance(post.get("tags"), list) or any(
            not isinstance(t, dict) or set(t) != {"name"} for t in post["tags"]
        ):
            STATE.payload_errors.append("tags are not [{name}]")
        # Authors: a list of single-key objects (id, email or slug).
        # The key may be absent entirely (Ghost defaults to the owner).
        authors = post.get("authors", None)
        if authors is not None and (
            not isinstance(authors, list)
            or any(
                not isinstance(a, dict) or set(a) not in ({"id"}, {"email"}, {"slug"})
                for a in authors
            )
        ):
            STATE.payload_errors.append("authors are not [{id|email|slug}]")
        for field in ("title", "slug", "status"):
            if field not in post:
                STATE.payload_errors.append(f"missing field {field}")
        if post.get("slug") == "force-ghost-error":
            self._send(422, {"errors": [{"message": "Validation error, cannot save post."}]})
            return
        self._send(201, {"posts": [{
            "id": FAKE_POST_ID,
            "url": f"https://digest.quantmarketsresearch.com/{post.get('slug')}/",
            "slug": post.get("slug"),
            "title": post.get("title"),
            "status": post.get("status"),
        }]})

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def main() -> int:
    checks = []

    def check(name, ok, extra=""):
        checks.append((name, ok))
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({extra})" if extra and not ok else ""))

    ghost_port = free_port()
    app_port = free_port()
    ghost = ThreadingHTTPServer(("127.0.0.1", ghost_port), FakeGhostHandler)
    threading.Thread(target=ghost.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env.update({
        "GHOST_EN_URL": f"http://127.0.0.1:{ghost_port}",
        "GHOST_EN_ADMIN_KEY": TEST_ADMIN_KEY,
        "GHOST_IT_URL": f"http://127.0.0.1:{ghost_port}/it",
        "GHOST_IT_ADMIN_KEY": TEST_ADMIN_KEY,
        "PUBLISH_SECRET": TEST_PUBLISH_SECRET,
        "PORT": str(app_port),
    })
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app",
         "--host", "127.0.0.1", "--port", str(app_port)],
        cwd=str(HERE), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        preexec_fn=os.setsid,
    )
    base = f"http://127.0.0.1:{app_port}"
    try:
        # Wait for the app to come up.
        up = False
        for _ in range(50):
            try:
                status, _ = http("GET", base + "/health")
                if status == 200:
                    up = True
                    break
            except Exception:
                pass
            time.sleep(0.2)
        check("app starts and answers /health", up)
        if not up:
            return 1

        status, body = http("GET", base + "/health")
        check("GET /health -> 200 {ok: true}",
              status == 200 and body == {"ok": True}, f"got {status} {body}")

        good = {
            "site": "en",
            "title": "ghost-publish test",
            "slug": "ghost-publish-test",
            "status": "published",
            "tags": ["markets-daily-digest"],
            "authors": ["marketsresearchlabs"],
            "mobiledoc": '{"version":"0.3.1","atoms":[],"cards":[],"markups":[],"sections":[[1,"p",[[0,[],0,"hi"]]]]}',
            "custom_excerpt": "test excerpt",
        }
        status, _ = http("POST", base + "/publish", good)
        check("POST /publish without Bearer -> 401", status == 401, f"got {status}")
        status, _ = http("POST", base + "/publish", good,
                         {"Authorization": "Bearer wrong-secret"})
        check("POST /publish with wrong Bearer -> 401", status == 401, f"got {status}")
        bad = dict(good)
        del bad["mobiledoc"]
        status, _ = http("POST", base + "/publish", bad,
                         {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        check("POST /publish missing mobiledoc -> 400", status == 400, f"got {status}")
        bad_site = dict(good, site="fr")
        status, _ = http("POST", base + "/publish", bad_site,
                         {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        check("POST /publish unknown site -> 400", status == 400, f"got {status}")

        before = len(STATE.requests)
        status, body = http("POST", base + "/publish", good,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        check("POST /publish EN -> 200 with id+url",
              status == 200 and body.get("id") == FAKE_POST_ID
              and body.get("url", "").endswith("/ghost-publish-test/"),
              f"got {status} {body}")
        en_seen = STATE.requests[before:]
        check("fake Ghost got exactly one EN request",
              len(en_seen) == 1 and en_seen[0][0] == "/ghost/api/admin/posts/",
              f"paths: {[r[0] for r in en_seen]}")
        check("Ghost JWT valid (kid/aud/expiry)",
              not STATE.jwt_errors, "; ".join(STATE.jwt_errors))
        check("posts payload shape (mobiledoc string, [{name}] tags, [{slug}] authors)",
              not STATE.payload_errors, "; ".join(STATE.payload_errors))
        if en_seen:
            sent = en_seen[0][2]["posts"][0]
            check("payload carries title/slug/status/excerpt",
                  sent.get("title") == "ghost-publish test"
                  and sent.get("slug") == "ghost-publish-test"
                  and sent.get("status") == "published"
                  and sent.get("custom_excerpt") == "test excerpt"
                  and sent.get("tags") == [{"name": "markets-daily-digest"}]
                  and sent.get("authors") == [{"slug": "marketsresearchlabs"}])

        # Author id strings are forwarded as {"id": ...}.
        before = len(STATE.requests)
        id_post = dict(good, authors=["6b01b739d46dbb0001644c84"],
                       slug="ghost-publish-test-author-id")
        status, body = http("POST", base + "/publish", id_post,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        id_seen = STATE.requests[before][2]["posts"][0] if len(STATE.requests) > before else {}
        check("author id string -> Ghost receives [{\"id\": ...}]",
              status == 200
              and id_seen.get("authors") == [{"id": "6b01b739d46dbb0001644c84"}],
              f"got {status} {body}")

        # Empty authors are omitted, not sent as [] (Ghost rejects []).
        before = len(STATE.requests)
        no_author_post = dict(good, authors=[], slug="ghost-publish-test-no-author")
        status, body = http("POST", base + "/publish", no_author_post,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        no_author_seen = STATE.requests[before][2]["posts"][0] if len(STATE.requests) > before else {}
        check("empty authors -> authors key omitted from Ghost payload",
              status == 200 and "authors" not in no_author_seen,
              f"got {status} {body}")

        before = len(STATE.requests)
        it_post = dict(good, site="it", slug="ghost-publish-test-it",
                       title="ghost-publish test it")
        status, body = http("POST", base + "/publish", it_post,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        it_seen = STATE.requests[before:]
        check("POST /publish IT -> 200 via /it/ base path",
              status == 200 and len(it_seen) == 1
              and it_seen[0][0] == "/it/ghost/api/admin/posts/",
              f"got {status} {body}, paths: {[r[0] for r in it_seen]}")

        err_post = dict(good, slug="force-ghost-error")
        status, body = http("POST", base + "/publish", err_post,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        check("Ghost error -> 502 carrying Ghost's message",
              status == 502 and "Validation error" in str(body.get("detail", "")),
              f"got {status} {body}")

        draft_post = dict(good, status="draft", slug="ghost-publish-test-draft")
        before = len(STATE.requests)
        status, body = http("POST", base + "/publish", draft_post,
                            {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        draft_seen = STATE.requests[before][2]["posts"][0] if len(STATE.requests) > before else {}
        check("POST /publish status=draft -> 200, Ghost receives a draft",
              status == 200 and body.get("status") == "draft"
              and draft_seen.get("status") == "draft",
              f"got {status} {body}")
        bad_status = dict(good, status="bogus")
        status, _ = http("POST", base + "/publish", bad_status,
                         {"Authorization": f"Bearer {TEST_PUBLISH_SECRET}"})
        check("POST /publish unknown status -> 400", status == 400, f"got {status}")
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        ghost.shutdown()

    failed = [name for name, ok in checks if not ok]
    print()
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
