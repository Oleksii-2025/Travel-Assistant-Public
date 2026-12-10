"""Imports every ORM model so ``Base.metadata`` is complete (used by Alembic).

Add each new module's models here.
"""

from app.db.base import Base
from app.modules.trains.budget import OjpRequestLog
from app.modules.users.models import User

__all__ = ["Base", "OjpRequestLog", "User"]
