"""Manual smoke test against the real OJP 2.0 API. Manual use only.

Never runs by default. It goes the production way — ``TrainsService`` with the shared
PostgreSQL budget — so its requests count against the key's budget like any other. It
needs ``OJP_API_KEY``, ``OJP_REQUESTOR_REF`` and ``DATABASE_URL`` (migrated with
``alembic upgrade head``) in the local ``.env``::

    $env:RUN_LIVE_TESTS = "1"; .venv\\Scripts\\python.exe -m pytest -q tests/live -m live

Three requests are sent (two LIR, one TR). Only counts and fixed codes are printed, never
the key.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta

import pytest

from app.core.config import ENV_FILE, load_settings
from app.db.session import Database
from app.modules.trains.models import ZURICH
from app.modules.trains.service import TrainsService

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_LIVE_TESTS") != "1", reason="manual: set RUN_LIVE_TESTS=1"
    ),
]


def test_ojp_station_and_trip_search() -> None:
    settings = load_settings(_env_file=ENV_FILE)
    if settings.database_url is None:
        pytest.skip("DATABASE_URL is not set in .env (the request budget needs it)")
    database = Database.from_settings(settings)
    service = TrainsService.from_settings(settings, database)
    if service is None:
        database.dispose()
        pytest.skip("OJP_API_KEY / OJP_REQUESTOR_REF are not set in .env")

    async def main() -> None:
        async with service:
            found = await service.search_stations("Bern", language="de", limit=5)
            assert found.stations, found.problem_codes
            origin = await service.search_stations("Zürich HB", language="de", limit=1)
            assert origin.stations, origin.problem_codes
            later = datetime.now(ZURICH) + timedelta(hours=2)
            search = await service.search_connections(
                origin_ref=origin.stations[0].stop_place_ref,
                origin_name=origin.stations[0].name,
                destination_ref=found.stations[0].stop_place_ref,
                destination_name=found.stations[0].name,
                local_date=later.date(),
                local_time=later.time().replace(second=0, microsecond=0, tzinfo=None),
                language="de",
                limit=3,
            )
            trips = search.result
            assert trips.connections, trips.problem_codes
            print(  # noqa: T201 - manual smoke test output
                f"stations={len(found.stations)} connections={len(trips.connections)}"
                f" skipped={trips.skipped} problems={trips.problem_codes}"
                f" ambiguous_time={search.requested.ambiguous_time}"
            )

    try:
        asyncio.run(main())
    finally:
        database.dispose()
