"""Request and response bodies of ``POST /api/v1/auth/telegram``."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class TelegramAuthRequest(BaseModel):
    """Documentation of the request body. The endpoint parses the body itself (strict
    JSON, no duplicate keys, exactly this field) so that every malformed body is a 400."""

    model_config = ConfigDict(extra="forbid", strict=True)

    init_data: str  # Telegram.WebApp.initData, unchanged


class SessionResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    expires_in: int  # seconds (SESSION_TTL)
