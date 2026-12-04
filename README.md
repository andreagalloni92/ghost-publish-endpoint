# ghost-publish — self-hosted replacement for Zapier

Publishes the Markets Daily Digest / Weekly / Monthly / guide articles
to the two Ghost sites without Zapier. The Zapier trial ends ~6 Dec 2026
and the Free plan (100 tasks/month) cannot cover the ~120 tasks/month the
two daily posts alone need, so this service takes over the one job Zapier
did: receive a finished post and create it on Ghost via the Ghost Admin
API (JWT signed with the site's Admin API key).

Sites:

- EN: `https://digest.quantmarketsresearch.com`
- IT: `https://digest.quantmarketsresearch.com/it`

Posts publish **automatically** — there is no approval step in this path
(Andrea's explicit decision, 3 Dec 2026). The morning *email* sends are
separate and still need his tap in chat.

## How it works

```
publish_*.py (Muse side)  --POST /publish + Bearer secret-->
ghost-publish (this service)  --POST /ghost/api/admin/posts/ + Ghost JWT-->
Ghost (EN or IT site, chosen by the "site" field)
```

`POST /publish` body:

```json
{
  "site": "en",
  "title": "Markets Daily Digest #013 2026.12.03",
  "slug": "markets-daily-digest-2026-12-03",
  "status": "published",
  "tags": ["markets-daily-digest"],
  "authors": ["6b01b739d46dbb0001644c84"],
  "mobiledoc": "<mobiledoc JSON as a string>",
  "custom_excerpt": "..."
}
```

Authors are Ghost author ids (24 hex chars) or email addresses.
A plain name does **not** work: Ghost rejects `{"name": ...}` with
`Validation error, cannot save post`. The MarketsResearchLabs staff
ids are `6b01b739d46dbb0001644c84` (EN) and
`6b01b75f28a9640001b63d78` (IT), verified 2026-12-03. An empty authors
list is omitted from the Ghost request (Ghost then defaults to the
owner staff user) instead of being sent as `[]`, which Ghost also
rejects.

`GET /health` returns `{"ok": true}`.

## 1. Create the two Ghost Admin API keys

In **each** site's Ghost Admin (EN, then IT):

1. Settings → Integrations → **Add custom integration**
2. Name it e.g. `ghost-publish`
3. Copy the **Admin API key** (format `id:secret`, both hex) into `.env`
   as `GHOST_EN_ADMIN_KEY` / `GHOST_IT_ADMIN_KEY`

The key grants full admin access to that site — treat it like a password.

## 2. Deploy

On the VPS, in this directory:

```bash
cp .env.example .env        # then fill in the real keys + secret
docker compose up -d --build
docker compose logs -f      # check it started; it refuses to start
                            # with missing keys/secret (fails loudly)
curl http://127.0.0.1:8000/health   # {"ok": true}
```

Generate the shared secret with:

```bash
openssl rand -hex 32
```

## 3. Expose it over HTTPS (reverse proxy)

The container binds `127.0.0.1:8000` only — it is never public by itself.
Expose it through your reverse proxy with TLS. Example nginx location
(adapt hostnames/paths to your setup; the public URL is what the publish
scripts will call as `PUBLISH_ENDPOINT_URL`):

```nginx
location /ghost-publish/ {
    proxy_pass http://127.0.0.1:8000/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 60s;
}
```

Notes:

- The proxy must pass the `Authorization` header through (nginx does by
  default); the Bearer secret is the only thing standing between the
  internet and publishing to the blog, so HTTPS is mandatory.
- No path prefix is required — `https://publish.example.com/` with
  `proxy_pass http://127.0.0.1:8000/;` at `/` works too. Whatever public
  URL you choose, that is `PUBLISH_ENDPOINT_URL` (no trailing slash).

## 4. Test

Health check (from the VPS):

```bash
curl http://127.0.0.1:8000/health
# {"ok": true}
```

Real publish test (from any machine that can reach the public URL).
This creates a real draft — use `"status": "draft"` for the first
test, then verify it in Ghost Admin (or
`curl -s -o /dev/null -w "%{http_code}\n" <url>`, which must return
404 for a draft) and delete it there:

```bash
curl -s -X POST "$PUBLISH_ENDPOINT_URL/publish" \
  -H "Authorization: Bearer $PUBLISH_SECRET" \
  -H "Content-Type: application/json" \
  -d @- <<'EOF'
{
  "site": "en",
  "title": "ghost-publish test — delete me",
  "slug": "ghost-publish-test-delete-me",
  "status": "draft",
  "tags": ["markets-daily-digest"],
  "authors": ["6b01b739d46dbb0001644c84"],
  "mobiledoc": "{\"version\":\"0.3.1\",\"atoms\":[],\"cards\":[[\"html\",{\"cardName\":\"html\",\"html\":\"<p>test</p>\"}]],\"markups\":[],\"sections\":[[10,0]]}",
  "custom_excerpt": "test post from the ghost-publish endpoint — delete me"
}
EOF
# → {"id": "...", "url": "https://digest.quantmarketsresearch.com/ghost-publish-test-delete-me/", "status": "draft", ...}
```

Then delete the test draft in Ghost Admin.

Local mock test (no Ghost, no Docker needed) — see `test_mock.py`:

```bash
pip install -r requirements.txt
python test_mock.py
# PASS — JWT, payload shape and all HTTP checks verified against a fake Ghost
```

## 5. Wire up the Muse side

The publish scripts in `~/workspace/market_data/ghost/` already call
`publish_client.publish(...)`. Those scripts live in the
[quant-markets-research](https://github.com/andreagalloni92/quant-markets-research)
repo (`newsletter/ghost/`). They use the endpoint when both env vars
are set, otherwise they fall back to the existing Zapier call — so
tomorrow morning still works before the endpoint is live.

Set in the environment the cron / scripts run in:

```bash
export PUBLISH_ENDPOINT_URL=https://publish.example.com   # your public URL
export PUBLISH_SECRET=<the same secret from .env>
```

Andrea shares `PUBLISH_SECRET` with Muse separately (Secure Vault),
never in chat.

## Draft or publish

The publish scripts default to publishing live — that is what the
morning cron does, and it stays that way. To save a post as a draft
instead, to review it in Ghost Admin before it goes live:

```bash
python3 publish_ghost_en_mobiledoc.py --status draft
```

`--status` accepts `published` (default) or `draft`, and works on all
10 publish scripts on both paths (endpoint and Zapier fallback). The
endpoint itself rejects any other status value with a 400. A draft
goes through the endpoint the same way; open it in Ghost Admin to
review, edit, and publish when ready.

## Security notes

- `PUBLISH_SECRET` and both Admin API keys live only in `.env` on the
  VPS (and in the Muse-side secret store). Never in git, never in chat,
  never in a URL or a log.
- The service logs only title/slug/site/status — never mobiledoc content
  or secrets.
- The container runs as a non-root user and listens on localhost only.
- If a key or the secret ever leaks: rotate it (new custom integration /
  new `openssl rand -hex 32`), update `.env`, `docker compose up -d`,
  and update the Muse-side secret the same day.
- Ghost Admin API keys are per site: the EN key cannot publish to IT
  and vice versa.

## Files

- `app.py` — FastAPI service (`POST /publish`, `GET /health`)
- `requirements.txt` — pinned dependencies
- `Dockerfile`, `docker-compose.yml` — container, localhost-bound
- `.env.example` — config template (copy to `.env`)
- `test_mock.py` — mock-Ghost end-to-end test
