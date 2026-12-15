from datetime import datetime
from typing import Generic, Self, TypeVar

from pydantic import BaseModel, Field, model_validator

from app.models import SCOPE_PERMISSIONS, DeviceType, Permission, Priority, Status, TokenScope

T = TypeVar("T")


# --- Notifications ---


class NotificationCreate(BaseModel):
    title: str = Field(max_length=500)
    message: str | None = None
    priority: Priority = Priority.medium
    source: str | None = Field(default=None, max_length=255)
    notification_icon: str | None = Field(default=None, max_length=64)
    metadata: dict | None = None  # type: ignore[type-arg]


class NotificationUpdate(BaseModel):
    status: Status | None = None


class NotificationResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    user_id: str
    title: str
    message: str | None
    priority: Priority
    status: Status
    source: str | None
    notification_icon: str | None
    created_at: datetime
    read_at: datetime | None
    metadata: dict | None = Field(default=None, alias="metadata_")  # type: ignore[type-arg]


# --- Urgent products ---


class UrgentProductMark(BaseModel):
    household_id: int
    item_id: int
    name: str = Field(min_length=1, max_length=255)
    category_id: int | None = None
    category_name: str | None = Field(default=None, max_length=255)


class UrgentProductResponse(UrgentProductMark):
    model_config = {"from_attributes": True}

    created_at: datetime


class UrgentCategory(BaseModel):
    household_id: int
    id: int | None
    name: str | None
    count: int


class UrgentProductsResponse(BaseModel):
    categories: list[UrgentCategory]
    items: list[UrgentProductResponse]


# --- Tokens ---


class TokenCreate(BaseModel):
    name: str = Field(max_length=255)
    device_type: DeviceType = DeviceType.other
    scope: TokenScope = TokenScope.write
    permissions: list[Permission] | None = None


class TokenResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    name: str
    device_type: DeviceType
    scope: TokenScope
    permissions: list[Permission] | None = None
    last_used_at: datetime | None
    created_at: datetime
    expires_at: datetime | None

    @model_validator(mode="after")
    def _fill_legacy_permissions(self) -> Self:
        # Responses always carry a concrete permission list: legacy rows (permissions NULL)
        # fall back to the coarse scope mapping.
        if self.permissions is None:
            self.permissions = sorted(SCOPE_PERMISSIONS[self.scope], key=lambda p: p.value)
        return self


class TokenCreatedResponse(TokenResponse):
    token: str  # plaintext, shown only once


class TokenUpdate(BaseModel):
    permissions: list[Permission]


# --- One-time links ---


class OneTimeLinkCreate(BaseModel):
    name: str = Field(max_length=255)
    description: str | None = Field(default=None, max_length=500)
    expires_in_hours: int = Field(default=168, ge=1, le=8760)  # default 7 days
    notify_on_open: bool = False
    notify_title: str | None = Field(default=None, max_length=500)
    notify_message: str | None = None
    notify_priority: Priority = Priority.low


class OneTimeLinkResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    name: str
    description: str | None
    notify_on_open: bool
    notify_title: str | None
    notify_message: str | None
    notify_priority: Priority
    created_at: datetime
    expires_at: datetime
    redeemed_at: datetime | None
    clicks_remaining: int
    revoked_at: datetime | None


class OneTimeLinkCreatedResponse(OneTimeLinkResponse):
    url: str  # full shareable URL; the secret is shown only this once


class OneTimeLinkTopUp(BaseModel):
    clicks: int = Field(default=1, ge=1, le=100)


# --- Push (UnifiedPush) ---


class PushRegister(BaseModel):
    # A UnifiedPush endpoint URL, e.g. "https://ntfy.sh/upABCDEF1234". The URL is itself the
    # delivery capability, so the server POSTs notification JSON to it with no auth.
    endpoint: str = Field(max_length=2048)


# --- Management key ---


class ManagementKeyStatus(BaseModel):
    model_config = {"from_attributes": True}

    exists: bool
    created_at: datetime | None = None
    last_used_at: datetime | None = None


class ManagementKeyCreated(BaseModel):
    created_at: datetime
    key: str  # plaintext, shown only once


# --- User ---


class UserResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    email: str
    name: str
    created_at: datetime
    last_login_at: datetime


# --- Pagination ---


class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int
