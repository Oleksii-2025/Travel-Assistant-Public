"""``current_user``: the typed context of a private ``/api/v1`` request.

``SessionAuthMiddleware`` authenticates the request before routing and stores a
``CurrentUser``; private endpoints declare ``user: SessionUser`` (``Annotated`` with
``Depends(current_user)``).
A website guest is a ``GuestUser``: ``SessionUser`` refuses it (403), so an
endpoint is open to guests only if it asks for ``Caller`` *and* its route is in
``GUEST_API_V1_ROUTES``.
Used on a path the middleware does not protect (a public path), it fails loudly (500)
instead of serving the request without a user.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.core.errors import ApiError
from app.modules.auth.middleware import STATE_KEY, CurrentUser, GuestUser


def current_user(request: Request) -> CurrentUser:
    user = current_caller(request)
    if isinstance(user, GuestUser):
        raise ApiError(403, "guest_not_allowed")
    return user


def current_caller(request: Request) -> CurrentUser | GuestUser:
    user = getattr(request.state, STATE_KEY, None)
    if not isinstance(user, CurrentUser | GuestUser):
        raise RuntimeError("current_user used on a route that is not protected")
    return user


SessionUser = Annotated[CurrentUser, Depends(current_user)]
Caller = Annotated[CurrentUser | GuestUser, Depends(current_caller)]

__all__ = ["Caller", "CurrentUser", "GuestUser", "SessionUser", "current_caller", "current_user"]
