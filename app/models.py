import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.sqlite import JSON
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Priority(enum.StrEnum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class Status(enum.StrEnum):
    unread = "unread"
    read = "read"
    archived = "archived"


class DeviceType(enum.StrEnum):
    android = "android"
    gnome = "gnome"
    other = "other"


class TokenScope(enum.StrEnum):
    write = "write"  # create, not delete
    read = "read"  # read + mark-as-read
    delete = "delete"  # delete only
    full = "full"  # everything (not recommended)


class Permission(enum.StrEnum):
    read_notifications = "read_notifications"
    write_notifications = "write_notifications"
    delete_notifications = "delete_notifications"
    create_onetime_links = "create_onetime_links"
    manage_onetime_links = "manage_onetime_links"
    rw_produce = "rw_produce"  # read and write urgent shopping products


ALL_PERMISSIONS = frozenset(Permission)

# Legacy coarse scopes map onto granular permissions; used when a token row predates
# the permissions column (permissions IS NULL) and by the startup backfill.
SCOPE_PERMISSIONS: dict[TokenScope, frozenset[Permission]] = {
    TokenScope.read: frozenset({Permission.read_notifications}),
    TokenScope.write: frozenset({Permission.write_notifications}),
    TokenScope.delete: frozenset({Permission.delete_notifications}),
    TokenScope.full: ALL_PERMISSIONS,
}

PERMISSION_LABELS: dict[Permission, str] = {
    Permission.read_notifications: "Read notifications (and mark read/archived)",
    Permission.write_notifications: "Send notifications",
    Permission.delete_notifications: "Delete notifications",
    Permission.create_onetime_links: "Create one-time links",
    Permission.manage_onetime_links: "List and revoke one-time links",
    Permission.rw_produce: "RW produce (urgent shopping products)",
}


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    sub: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_login_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    notifications: Mapped[list["Notification"]] = relationship(back_populates="user")
    tokens: Mapped[list["ClientToken"]] = relationship(back_populates="user")
    push_devices: Mapped[list["PushDevice"]] = relationship(back_populates="user")


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notification_user_created", "user_id", "created_at"),
        Index("ix_notification_user_status", "user_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[Priority] = mapped_column(Enum(Priority), default=Priority.medium)
    status: Mapped[Status] = mapped_column(Enum(Status), default=Status.unread)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    notification_icon: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    metadata_: Mapped[dict | None] = mapped_column(  # type: ignore[type-arg]
        "metadata", JSON, nullable=True
    )

    user: Mapped["User"] = relationship(back_populates="notifications")


class ClientToken(Base):
    __tablename__ = "client_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    # SHA-256 of the raw token for O(1) indexed lookup (see auth.lookup_hash).
    # Nullable so tokens created before this column can be backfilled on first use.
    token_lookup: Mapped[str | None] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(255))
    device_type: Mapped[DeviceType] = mapped_column(Enum(DeviceType), default=DeviceType.other)
    scope: Mapped[TokenScope] = mapped_column(
        Enum(TokenScope), default=TokenScope.write, server_default="write"
    )
    # Granular permissions; NULL means legacy row — effective permissions then come from
    # SCOPE_PERMISSIONS[scope] until the startup backfill fills the column.
    permissions: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship(back_populates="tokens")

    @property
    def effective_permissions(self) -> frozenset[Permission]:
        if self.permissions is None:
            return SCOPE_PERMISSIONS[self.scope]
        return frozenset(Permission(p) for p in self.permissions)


class ManagementKey(Base):
    __tablename__ = "management_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), unique=True, index=True
    )
    key_hash: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    # SHA-256 of the raw key for O(1) indexed lookup (see auth.lookup_hash).
    key_lookup: Mapped[str | None] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship()


class PushDevice(Base):
    """A UnifiedPush endpoint registered to receive push for a user.

    One row per endpoint URL; a user may have several (phone, tablet, ...). The endpoint URL
    is itself the delivery capability — the server POSTs the notification JSON straight to it
    with no auth. Endpoints the distributor reports as gone (HTTP 404 / 410) are pruned by the
    sender (see app.push).
    """

    __tablename__ = "push_devices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(String(2048), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship(back_populates="push_devices")


class OneTimeLink(Base):
    """A secret URL redeemable a limited number of times via unauthenticated GET /l/{secret}.

    Only the SHA-256 of the secret is stored (see auth.lookup_hash); the full URL is
    shown once at creation. Each redemption decrements clicks_remaining with a
    conditional UPDATE (clicks_remaining > 0 AND revoked_at IS NULL AND expires_at > now)
    so concurrent GETs can never over-redeem. redeemed_at records the last successful
    redemption. revoked_at marks a soft revoke; exhausted and revoked rows are kept so
    invalid opens stay attributable.
    """

    __tablename__ = "one_time_links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    secret_lookup: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    notify_on_open: Mapped[bool] = mapped_column(Boolean, default=False)
    notify_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    notify_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    notify_priority: Mapped[Priority] = mapped_column(Enum(Priority), default=Priority.low)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    clicks_remaining: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship()


class UrgentProduct(Base):
    """A KitchenOwl product marked urgent; the row's existence is the urgent state.

    Keyed by KitchenOwl's own household and item ids, so renaming a product keeps it urgent.
    Names and category are copies for clients that don't talk to KitchenOwl (the wall panel).
    """

    __tablename__ = "urgent_products"

    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), primary_key=True)
    household_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    item_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(255))
    category_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class OAuthClient(Base):
    """A public OAuth client registered through Dynamic Client Registration (RFC 7591).

    CIMD clients aren't stored: their client_id is a URL we fetch instead.
    """

    __tablename__ = "oauth_clients"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # the client_id
    client_name: Mapped[str] = mapped_column(String(255))
    client_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    redirect_uris: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class OAuthGrant(Base):
    """A user's authorization of one OAuth client (e.g. Claude) — one per user and client.

    Revoking the grant deletes every code and token issued under it.
    """

    __tablename__ = "oauth_grants"
    __table_args__ = (Index("ix_oauth_grant_user_client", "user_id", "client_id", unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    # For CIMD clients the client_id is the URL of their metadata document.
    client_id: Mapped[str] = mapped_column(String(2048))
    client_name: Mapped[str] = mapped_column(String(255))
    client_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    scope: Mapped[str] = mapped_column(Text)  # space-separated, as last consented
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship()


class OAuthAuthorizationCode(Base):
    __tablename__ = "oauth_authorization_codes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    grant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oauth_grants.id", ondelete="CASCADE"), index=True
    )
    code_lookup: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    redirect_uri: Mapped[str] = mapped_column(String(2048))
    code_challenge: Mapped[str] = mapped_column(String(128))
    scope: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class OAuthTokenKind(enum.StrEnum):
    access = "access"
    refresh = "refresh"


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    grant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oauth_grants.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[OAuthTokenKind] = mapped_column(Enum(OAuthTokenKind))
    # SHA-256 of the opaque token (see auth.lookup_hash); the plaintext is never stored.
    token_lookup: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scope: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime)

    grant: Mapped["OAuthGrant"] = relationship()
