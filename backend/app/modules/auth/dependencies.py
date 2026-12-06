"""``current_user``: the typed context of a private ``/api/v1`` request.
``SessionAuthMiddleware`` authenticates the request before routing and stores a
``CurrentUser``; private endpoints declare ``user: SessionUser`` (``Annotated`` with
``Depends(current_user)``). Used on a path the middleware does not protect (a public path),
it fails loudly (500) instead of serving the request without a user.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.modules.auth.middleware import STATE_KEY, CurrentUser


def current_user(request: Request) -> CurrentUser:
    user = getattr(request.state, STATE_KEY, None)
    if not isinstance(user, CurrentUser):
        raise RuntimeError("current_user used on a route that is not protected")
    return user


SessionUser = Annotated[CurrentUser, Depends(current_user)]

__all__ = ["CurrentUser", "SessionUser", "current_user"]
