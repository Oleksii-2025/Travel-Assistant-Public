"""The application of ``offline_preview.mjs``: test data only, no network.

The real FastAPI application runs in this process behind JSON lines on stdin/stdout. There
is no server and no open port. Travelpayouts, OJP and the database are the stand-ins of
``tests``; every setting is an obviously fake value and ``.env`` is never read. As a second
guard, a connection to any address but this process's own event loop raises.

``--partner``: both projects of the partner links are on over a stand-in of the Links API and
the made-up host ``partner.example``. That host is approved in this process only; the lists
of the application stay as they are.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import socket
import sys
import time
from datetime import date, timedelta
from functools import partial
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.core.config import load_settings
from app.main import create_app
from app.modules.flights import links_router, links_service
from app.modules.outbound import signing, targets
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS, FakeBudget
from tests.test_auth_api import TELEGRAM_ID, init_data
from tests.test_flights_api import Provider, rec, service_for
from tests.test_flights_links_projects import (
    MARKER,
    MINIAPP,
    PARTNERS,
    SOURCES,
    TRS,
    WEBSITE,
    registry,
)
from tests.test_flights_links_projects import Provider as LinksProvider
from tests.test_trains_api import MonotonicClock, Ojp, trains_service
from tests.test_users import Clock, FakeDatabase

ORIGIN = "https://app.example.test"
_DAY = re.compile(rb"\d{4}-\d\d-\d\d(?=T)")


def refuse_network() -> None:
    """Only asyncio's own loopback socket pair may connect; PostgreSQL's port may not."""
    connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> None:
        host, port = (address[0], address[1]) if isinstance(address, tuple) else (address, 0)
        if host not in ("127.0.0.1", "::1") or port == 5432:
            raise OSError("offline preview: network access refused")
        connect(self, address)

    socket.socket.connect = guarded  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded  # type: ignore[method-assign,assignment]


def flights_answer(request: httpx.Request) -> httpx.Response:
    """A few one-way Economy records in the requested month, as the real method has them."""
    first = date.fromisoformat(request.url.params["month"]).replace(day=1)
    data = [rec(str(first + timedelta(n)), 59 + n) for n in (4, 11, 14, 20, 26)]
    return httpx.Response(200, json={"success": True, "currency": "chf", "data": data})


class TrainAnswers(Ojp):
    """The saved OJP answers, moved to the requested day (always the same connections)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        asked = re.search(rb"<DepArrTime>(\d{4}-\d\d-\d\d)", request.content)
        saved = re.search(rb"<TimetabledTime>(\d{4}-\d\d-\d\d)", response.content)
        if asked is None or saved is None:
            return response
        shift = date.fromisoformat(asked[1].decode()) - date.fromisoformat(saved[1].decode())
        moved = _DAY.sub(
            lambda m: str(date.fromisoformat(m[0].decode()) + shift).encode(), response.content
        )
        return httpx.Response(200, content=moved)


def partner_settings() -> dict[str, Any]:
    """Both projects on; the test hosts approved for this process only."""
    links_service.MINIAPP_SOURCE_HOSTS = SOURCES  # type: ignore[misc]
    check = partial(targets.is_allowed_target, allowed_hosts=targets.ALLOWED_HOSTS | PARTNERS)
    links_router.is_allowed_target = check  # type: ignore[assignment]
    signing.is_allowed_target = check  # type: ignore[assignment]
    return {
        "partner_links_miniapp_enabled": True,
        "travelpayouts_miniapp_trs": str(TRS[MINIAPP]),
        "travelpayouts_miniapp_marker": MARKER[MINIAPP],
        "partner_links_web_enabled": True,
        "travelpayouts_web_trs": str(TRS[WEBSITE]),
        "travelpayouts_web_marker": MARKER[WEBSITE],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dist")
    parser.add_argument("--partner", action="store_true")
    options = parser.parse_args()
    refuse_network()
    settings = load_settings(
        _env_file=None,
        **(
            FAKE_SECRETS
            | {
                "app_env": "test",
                "travelpayouts_marker": FAKE_MARKER,
                "travelpayouts_market": "ch",
                "miniapp_url": f"{ORIGIN}/",
                "miniapp_dist_path": options.dist,
                "web_guest_enabled": True,
                "trains_enabled": True,
                "flights_enabled": True,
                "aviasales_search_links_enabled": True,
                "csp_mode": "enforce",
            }
            | (partner_settings() if options.partner else {})
        ),
    )
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "en")  # the test user of --telegram
    flights = Provider()
    flights.handler = flights_answer
    app = create_app(
        settings,
        users=UsersService(database.unit_of_work),
        clock=time.time,
        trains=trains_service(TrainAnswers(), FakeBudget(), MonotonicClock()),
        flights=service_for(settings, flights),
        partner_links=registry(LinksProvider(), sources=(MINIAPP, WEBSITE))
        if options.partner
        else None,
    )
    out, sys.stdout = sys.stdout, sys.stderr
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
        for line in sys.stdin:
            ask = json.loads(line)
            if ask.get("telegram"):  # signed with the fake bot token of the tests
                signed = init_data(auth_date=int(time.time()))
                out.write(json.dumps({"id": ask["id"], "init_data": signed}) + "\n")
                out.flush()
                continue
            answer = client.request(
                ask["method"],
                ask["path"],
                content=ask.get("body"),
                headers=ask.get("headers", {}),
                follow_redirects=False,
            )
            headers = [
                [name, value]
                for name, value in answer.headers.multi_items()
                if name not in ("content-length", "content-encoding")
            ]
            body = base64.b64encode(answer.content).decode()
            reply = {"id": ask["id"], "status": answer.status_code, "headers": headers}
            out.write(json.dumps(reply | {"body": body}) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
