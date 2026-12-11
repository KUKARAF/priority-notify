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
