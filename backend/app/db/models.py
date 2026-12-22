"""Imports every ORM model so ``Base.metadata`` is complete (used by Alembic).

Add each new module's models here.
"""

from app.db.base import Base
from app.modules.flights.budget import TravelpayoutsPause, TravelpayoutsRequestLog
from app.modules.flights.graphql_budget import (
    TravelpayoutsGraphqlPause,
    TravelpayoutsGraphqlRequestLog,
)
from app.modules.flights.links_budget import (
    TravelpayoutsLinksPause,
    TravelpayoutsLinksRequestLog,
)
from app.modules.trains.budget import OjpRequestLog
from app.modules.users.models import User

__all__ = [
    "Base",
    "OjpRequestLog",
    "TravelpayoutsGraphqlPause",
    "TravelpayoutsGraphqlRequestLog",
    "TravelpayoutsLinksPause",
    "TravelpayoutsLinksRequestLog",
    "TravelpayoutsPause",
    "TravelpayoutsRequestLog",
    "User",
]
