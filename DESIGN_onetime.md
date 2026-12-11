# Design: one-time links + modular token permissions

Shared decisions for the implementation. File ownership is listed at the bottom — do not
edit files owned by another workstream.

## 1. Permissions model

New enum in `app/models.py` (already scaffolded):

```python
class Permission(enum.StrEnum):
    read_notifications = "read_notifications"
    write_notifications = "write_notifications"
    delete_notifications = "delete_notifications"
    create_onetime_links = "create_onetime_links"
    manage_onetime_links = "manage_onetime_links"
```

- `ClientToken.permissions`: nullable JSON column (`list[str] | None`). **NULL means legacy**:
  effective permissions come from `SCOPE_PERMISSIONS[token.scope]`:
  - `read`   → `{read_notifications}`
  - `write`  → `{write_notifications}`
  - `delete` → `{delete_notifications}`
  - `full`   → all five permissions
- `ClientToken.effective_permissions` property (scaffolded) is the single source of truth
  for enforcement. The `scope` column is kept for backward compatibility (old clients still
  POST `scope=...`); when `permissions` is set it overrides `scope` entirely.
- Token creation API accepts either `permissions: [...]` (new) or `scope: "..."` (legacy,
  default `write`). If `permissions` is given it is stored as-is; `scope` column keeps its
  legacy value and is ignored for enforcement.
- `TokenResponse.permissions` is always a concrete list (filled from the scope mapping when
  the column is NULL) — pydantic `model_validator(mode="after")`.
- New `PATCH /api/tokens/{token_id}` (session or management key) accepts
  `{"permissions": [...]}` to grant/revoke individual permissions.

### Migration of existing rows

- Alembic revision (down_revision = `3f9a1c2b7d84`): adds `client_tokens.permissions`
  (JSON, nullable) and creates the `one_time_links` table. Schema only.
- Data backfill runs at startup in `app/main.py` lifespan via
  `app.database.backfill_token_permissions(conn)` (already scaffolded): idempotent
  `UPDATE client_tokens SET permissions=<json> WHERE permissions IS NULL AND scope=<scope>`
  for each of the four scopes. Covers both alembic-managed and create_all-managed DBs.

### require_scope

`app/auth.py` keeps the decorator name and shape: `require_scope(*required: Permission)`.
Browser sessions (token is None) remain unrestricted. A token must hold **all** listed
permissions (`set(required) <= token.effective_permissions`), else 403. Route call sites
change `TokenScope.read` → `Permission.read_notifications`, etc. (notifications.py, push.py).

### OAuth / MCP coherence

- OAuth consent scopes (`oauth.SCOPES`) are unchanged; there are no MCP tools for one-time
  links, so no new OAuth scope strings.
- `oauth.API_TOKEN_SCOPES` dict is replaced by `oauth.api_token_scopes(token: ClientToken)
  -> frozenset[str]` computed from `effective_permissions`:
  - full permission set → `frozenset(SCOPES)` (preserves legacy `full` behavior)
  - otherwise union of: read_notifications → `notifications:read`,
    write_notifications → `notifications:write`, delete_notifications → `notifications:delete`,
    plus `user.profile:read` whenever any permission is held (legacy behavior).
  - onetime permissions map to no MCP scopes.
- `app/routes/mcp.py` `_authenticate` uses `api_token_scopes(ct)`. OAuth token issuance and
  `app/routes/oauth.py` need no behavioral change.

## 2. One-time links

Model `OneTimeLink` (`one_time_links` table, scaffolded in models.py):
`id`, `user_id` (FK), `name` (creator label, never exposed on redemption),
`secret_lookup` (SHA-256 hex of the secret, unique index — same pattern as
`ClientToken.token_lookup`), `notify_on_open` (bool, default False),
`notify_title` / `notify_message` / `notify_priority` (default `low`),
`expires_at` (required), `redeemed_at` (nullable), `created_at`.

- Secret: `secrets.token_urlsafe(32)` via `auth.generate_api_token()`; only
  `auth.lookup_hash(secret)` is stored. Full URL shown **once** at creation.
  Lookup is by indexed SHA-256 equality (repo's established pattern for 256-bit random
  secrets); after row fetch, verify with `secrets.compare_digest` for form.
- URLs: `{settings.public_url}/l/{secret}`.
- Timestamps: naive UTC (`datetime.now(UTC).replace(tzinfo=None)`) to match SQLite
  DateTime round-tripping (see `oauth.utcnow`).

### Endpoints

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/api/onetime-links/` | `require_scope(Permission.create_onetime_links)` | 201, body `OneTimeLinkCreate`, returns `OneTimeLinkCreatedResponse` incl. `url` (only time it's shown) |
| GET | `/api/onetime-links/` | `require_scope(Permission.manage_onetime_links)` | own links, newest first, `list[OneTimeLinkResponse]` (no secrets) |
| DELETE | `/api/onetime-links/{link_id}` | `require_scope(Permission.manage_onetime_links)` | 204, revoke (hard delete), 404 if not owned |
| GET | `/l/{secret}` | **none** — the secret is the credential | redemption, see below |

`OneTimeLinkCreate` (scaffolded in schemas.py): `name` (≤255), `expires_in_hours`
(default 168 = 7 days, 1..8760), `notify_on_open` (default False), optional
`notify_title` (≤500), `notify_message`, `notify_priority` (default `low`).

### Redemption semantics (GET /l/{secret})

1. Per-IP in-memory rate limit: 30 attempts / 60 s sliding window → 429. Module-level
   dict in `app/routes/onetime.py`, prune stale entries; no new dependency.
2. Atomic claim: single conditional
   `UPDATE one_time_links SET redeemed_at=:now WHERE secret_lookup=:h AND redeemed_at IS NULL AND expires_at > :now`
   then commit. `rowcount == 1` ⇒ this caller won the race. Concurrent GETs: exactly one 200.
3. On success: if `notify_on_open`, send the creator a notification via
   `create_notification_for` (SSE + push for free): title = `notify_title` or
   `"Link opened: {name}"`, message = `notify_message`, priority = `notify_priority`,
   source = `"onetime-link"`. Wrap in try/except — notification failure must never fail
   the redemption. Never log the secret or URL.
4. `rowcount == 0` ⇒ SELECT by lookup to classify: no row → 404 `not_found`;
   `redeemed_at` set → 410 `already_used`; else → 410 `expired`.
   No link metadata (name, messages, owner) is ever revealed to the redeemer.
5. Content negotiation: `Accept: text/html` → render `templates/onetime_result.html`
   (standalone page, Jinja autoescape, generic text per state); otherwise JSON
   `{"status": "success"|"already_used"|"expired"|"not_found"|"rate_limited"}`.
   HTTP codes: 200 / 410 / 410 / 404 / 429.

## 3. GUI (tokens page)

- Create-token form: replace the scope `<select>` with a permission picker — type-ahead
  text input filtering a dropdown of `PERMISSION_LABELS`, selected permissions as
  removable pills (× button). Default selection: `write_notifications`. `createToken`
  POSTs `{name, device_type, permissions}`.
- Active tokens table: render permission pills from `t.effective_permissions|sort`.
- New "One-time links" card: create form (name, expiry hours, notify-on-open checkbox,
  optional message + priority), reveal card with the full URL + Copy (reuse
  `token-reveal` / `token-value-row` styles), and a table of own links with
  Active/Used/Expired status and Revoke. All user strings via `textContent`/`escapeHtml`.
- `frontend.py tokens_page` passes `links`, `permission_options`
  (`[{"value", "label"}]` from `PERMISSION_LABELS`).

## 4. File ownership

- **Scaffold (done by coordinator, do not rewrite)**: `app/models.py`,
  `app/database.py`, `app/main.py`, one-time schemas in `app/schemas.py`,
  stub `app/routes/onetime.py`, this file.
- **A — permissions backend**: `app/auth.py`, token schemas in `app/schemas.py`,
  `app/routes/tokens.py`, `app/routes/notifications.py`, `app/routes/push.py`,
  `app/oauth.py`, `app/routes/mcp.py`, new alembic revision.
- **B — one-time links backend**: `app/routes/onetime.py` (fill in the stub routers),
  `app/templates/onetime_result.html`.
- **C — GUI**: `app/routes/frontend.py`, `app/templates/tokens.html`,
  `app/static/app.js`, `app/static/style.css`.
- **D — tests**: `tests/*` (after A/B/C land).

## 5. Implementation notes (post-implementation)

- The 403 detail is now "Token permissions insufficient for this operation".
- SQLAlchemy's `JSON` type persists Python `None` as JSON text `'null'` (not SQL NULL)
  unless `none_as_null=True`. Rows created via the legacy `scope` path after this change
  therefore store `'null'`; they deserialize back to `None`, so `effective_permissions`
  and `TokenResponse` still fall back to the scope mapping correctly. Genuine
  pre-migration rows (column added by alembic) carry true SQL NULL and are rewritten by
  the startup backfill. No behavioral difference either way.
- The redemption rate limiter (`_redeem_attempts` in `app/routes/onetime.py`) is
  module-level; `tests/conftest.py` has an autouse fixture resetting it between tests.
- Alembic revision `a9c3e7f1b2d4` (schema only) verified with upgrade → `alembic check`
  (no drift) → downgrade → upgrade on a scratch SQLite DB.

## 6. Extension: click balance, top-ups, descriptions, soft revoke, invalid-open analytics

Shared contract for the extension workstreams (A backend, B analytics, C GUI, D tests).
Everything below is decided — implement to this contract, do not renegotiate.

### 6.1 Schema (workstream A)

`OneTimeLink` gains three columns (model in `app/models.py`):

```python
description: Mapped[str | None] = mapped_column(String(500), nullable=True)
clicks_remaining: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
```

- `redeemed_at` keeps its column but now means **last successful redemption** — set on
  every successful claim, not just the first.
- A link is redeemable while `clicks_remaining > 0 AND revoked_at IS NULL AND expires_at > now`.
- Exhausted (`clicks_remaining == 0`) and revoked rows are **never deleted** — they must stay
  detectable for invalid-open analytics.
- Creation always starts at 1 click; `OneTimeLinkCreate` accepts NO initial click count.

Pydantic (`app/schemas.py`, one-time section):
- `OneTimeLinkCreate` gains `description: str | None = Field(default=None, max_length=500)`.
- `OneTimeLinkResponse` gains `description: str | None`, `clicks_remaining: int`,
  `revoked_at: datetime | None` (all `from_attributes`).
- New `OneTimeLinkTopUp(BaseModel)`: `clicks: int = Field(default=1, ge=1, le=100)`.

### 6.2 Endpoints (workstream A, `app/routes/onetime.py`)

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/api/onetime-links/{link_id}/topup` | `require_scope(Permission.manage_onetime_links)` | body optional `OneTimeLinkTopUp` (`payload: OneTimeLinkTopUp \| None = None`; absent/`{}` → 1 click). 200 → updated `OneTimeLinkResponse`. 404 missing/not owned. **410** if revoked or expired (chosen over 409; detail `"One-time link is revoked or expired"`). Topping up an *exhausted* link is allowed and resurrects it. |
| DELETE | `/api/onetime-links/{link_id}` | same | **soft revoke**: sets `revoked_at = now` (naive UTC), keeps 204 + path. Idempotent: already-revoked owned link → 204, `revoked_at` unchanged. 404 missing/not owned. |

- Topup is one atomic conditional UPDATE:
  `UPDATE one_time_links SET clicks_remaining = clicks_remaining + :n
   WHERE id = :id AND user_id = :uid AND revoked_at IS NULL AND expires_at > :now`.
  `rowcount == 0` → SELECT to classify 404 vs 410. On success re-SELECT the owned row and
  return `OneTimeLinkResponse.model_validate(row)`. Log
  `onetime_link_topped_up` (link_id, user_id, clicks, clicks_remaining=new balance).
- Redeem claim becomes:
  `UPDATE one_time_links SET clicks_remaining = clicks_remaining - 1, redeemed_at = :now
   WHERE secret_lookup = :h AND clicks_remaining > 0 AND revoked_at IS NULL AND expires_at > :now`.
  `rowcount == 1` wins; concurrent GETs can never over-redeem. Success path (notify, etc.)
  unchanged except the message fallback below.
- `rowcount == 0` classification (SELECT by lookup), in this priority order:
  no row → `not_found` (404); `revoked_at` set → `revoked` (410);
  `clicks_remaining == 0` → `already_used` (410); else → `expired` (410).
- Notify-on-open message fallback: `link.notify_message or link.description or
  f'The link "{link.name}" was opened.'`. Title stays
  `link.notify_title or f"Link opened: {link.name}"`.
- List endpoint unchanged in shape but now returns ALL own links incl. exhausted/revoked.
- Rate limiter untouched.

### 6.3 Invalid-open handling + analytics contract

Exact shared sentence (constant `INVALID_LINK_MESSAGE` in `app/routes/onetime.py`, and
hardcoded in the template):

> This link is not valid anymore. Please reach out to Rafa by other means.

For the three invalid states `revoked` / `already_used` / `expired` (existing row found):
1. `log.warning("onetime_invalid_open", link_id=row.id, user_id=row.user_id,
   link_name=row.name, state=state, ip=ip)` — NEVER the secret or its hash.
2. Fire-and-forget Umami event (workstream B module, wired by A):

```python
# app/routes/onetime.py
from app import analytics

_analytics_tasks: set[asyncio.Task[None]] = set()  # keep strong refs so tasks aren't GC'd

task = asyncio.create_task(
    analytics.track_event(
        "onetime-invalid-open",
        {"state": state, "link_id": row.id, "link_name": row.name},
        url="/l/[redacted]",
        ip=ip,
        user_agent=request.headers.get("user-agent"),
    )
)
_analytics_tasks.add(task)
task.add_done_callback(_analytics_tasks.discard)
```

Call it via the module attribute (`analytics.track_event`) so tests can monkeypatch
`app.analytics.track_event`. `track_event` itself never raises. Because the task is
fire-and-forget, **tests must `await asyncio.sleep(0)` after the HTTP response** before
asserting the spy was called.

3. JSON response for the three invalid states: `{"status": state, "message": INVALID_LINK_MESSAGE}`.
   `not_found` / `rate_limited` / `success` keep `{"status": state}` only.
   `not_found` fires NO analytics (nothing to attribute); `rate_limited` unchanged.
4. HTML (`onetime_result.html`, workstream C): one shared block for the three states with
   the exact sentence above; small state-specific headings "Link revoked" /
   "Link already used" / "Link expired". `success` / `not_found` / `rate_limited` blocks unchanged.

### 6.4 Analytics module (workstream B)

`app/config.py` Settings gains:
```python
UMAMI_URL: str = "https://analytics.osmosis.page"
UMAMI_WEBSITE_ID: str = "a5646329-cbd5-4703-a0b0-95e4a492fed9"
UMAMI_ENABLED: bool = True
```

New `app/analytics.py`:
```python
async def track_event(
    name: str,
    data: dict[str, str | int],
    url: str,
    ip: str | None,
    user_agent: str | None = None,
) -> None:
```
- Reads `get_settings()` at call time. If `not settings.UMAMI_ENABLED` or
  `not settings.UMAMI_WEBSITE_ID` → return silently (the structlog event in the caller
  still fires).
- POST `{UMAMI_URL.rstrip('/')}/api/send` with `httpx.AsyncClient(timeout=5)`, body:
  `{"type": "event", "payload": {"website": settings.UMAMI_WEBSITE_ID,
  "hostname": urlparse(settings.public_url).hostname, "url": url, "name": name,
  "data": data, "screen": "1920x1080", "language": "en-US"}}`.
- Headers: pass through the opener's `User-Agent` when given (Umami filters bot UAs;
  structlog is the source of truth). NO `X-Forwarded-For` — never spoof client IPs.
  `ip` is accepted for logging only, never sent to Umami.
- `url` is always the redacted path (`"/l/[redacted]"`); `data` carries only
  state/link_id/link_name. No secret material anywhere.
- Wrap EVERYTHING in try/except: any failure (connect error, timeout, non-2xx) →
  `log.warning("analytics_send_failed", ...)` (may include ip/error, never secrets) and return.
  The function must never raise and never block the redemption response.

Test isolation (already added by coordinator to `tests/conftest.py`): autouse fixture
sets env `UMAMI_ENABLED=false` and clears the `get_settings` cache around every test, so
the suite never hits the network. Analytics tests that exercise sending monkeypatch
httpx or re-enable settings explicitly.

### 6.5 Migration + startup fallback (workstream A)

- Alembic revision `c7e2a9d4f6b1` (`down_revision = "a9c3e7f1b2d4"`),
  `batch_alter_table("one_time_links")` adds: `description` String(500) nullable,
  `clicks_remaining` Integer nullable=False server_default='1', `revoked_at` DateTime nullable.
  After adding `clicks_remaining`, the migration ALSO runs the legacy backfill
  `UPDATE one_time_links SET clicks_remaining = CASE WHEN redeemed_at IS NULL THEN 1 ELSE 0 END`
  so alembic-managed DBs don't resurrect already-redeemed links. Downgrade drops the three columns.
- `app/database.py` gains `ensure_onetime_link_columns(conn: AsyncConnection)`: idempotent
  `PRAGMA table_info(one_time_links)`; ALTER TABLE ADD COLUMN for each missing column
  (`clicks_remaining INTEGER NOT NULL DEFAULT 1`); the CASE backfill runs ONLY when the
  `clicks_remaining` column was just added (never resets live balances on later startups).
  Called from `app/main.py` lifespan after `create_all`, next to `backfill_token_permissions`.

### 6.6 GUI (workstream C)

Files: `app/templates/tokens.html`, `app/templates/onetime_result.html`,
`app/static/app.js`, `app/static/style.css`. `frontend.py` needs no change (it already
passes all own links + `now`).

- Create form: optional "Short description" textarea `id="onetime-description"`,
  `maxlength="500"`, under the name field. `createOnetimeLink` sends
  `description: value || null`. Copy-URL-at-creation flow unchanged.
- Manage table columns: Name (description as muted second line), Clicks left, Status,
  Created, Expires, Actions. Status precedence (Jinja): `revoked_at` → Revoked;
  `clicks_remaining == 0` → Exhausted; `expires_at < now` → Expired; else Active.
  Badge classes `link-status revoked|exhausted|expired|active` (add the two new CSS rules
  next to the existing `.link-status.*`). Revoked/exhausted/expired rows get a muted row
  class; only Active rows get the "+1 click" button.
- Actions: `topUpOnetimeLink(id)` → POST `/api/onetime-links/{id}/topup` (no body),
  then `location.reload()` on success (matches existing reload patterns). Trash button
  keeps `revokeOnetimeLink(id, name)` with `confirm()`, but on success `location.reload()`
  (row stays, rendered revoked) instead of removing the row.
- All user strings via Jinja autoescape / `textContent` — never `|safe`.

### 6.7 File ownership (extension)

- **A — backend**: `app/models.py`, one-time schemas + `OneTimeLinkTopUp` in `app/schemas.py`,
  `app/routes/onetime.py`, `app/database.py`, `app/main.py`, new alembic revision.
- **B — analytics**: `app/analytics.py`, `app/config.py`, `tests/test_analytics.py`
  (module-level tests only; invalid-open wiring tests belong to D).
- **C — GUI**: `app/templates/tokens.html`, `app/templates/onetime_result.html`,
  `app/static/app.js`, `app/static/style.css`.
- **D — tests**: everything else under `tests/` (after A/B/C land), incl. updating
  existing assertions broken by the new contract (exact-equality JSON checks,
  `message is None` default-notification check, delete-removes-row checks).
- Coordinator already owns: this file, the `tests/conftest.py` analytics-disable fixture.
