"""``GET /out``: the shared signed redirect to a seller.

Public (no session: it is opened in the external browser by ``openLink``) and outside
``/api/v1``. Steps:

1. the per-IP limit ``out_ip`` (before the query string is looked at) → else 429;
2. ``OUTBOUND_SIGNING_KEY`` must be usable (``Feature.OUTBOUND_REDIRECT``) → else 503;
3. the raw query string: at most ``MAX_QUERY_BYTES``, ASCII, strictly parsed, exactly the
   parameters ``u``, ``exp`` and ``sig``, each once, nothing else;
4. ``OutboundSigner.verify`` (signature, expiry, maximum TTL, allowlist);
5. 302 to exactly the signed URL, ``Cache-Control: no-store``.

Every failure of steps 3–4 gets the same 400 page, whatever the reason, so the answer
says nothing about which check failed. Error pages are static HTML in the five interface
languages, without scripts, styles or request data. It is not an open redirector: only
a URL signed by this server and on the allowlist in code is ever sent in ``Location``.

Logs carry only the result (a fixed reason code) and, for a redirect, the allowlisted
host — never the URL, its query, the signature or the client address. The uvicorn access
log drops query strings (``AccessLogQueryFilter``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Final
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from app.core.ratelimit import RateLimits, client_ip
from app.modules.outbound.links import OUT_PATH
from app.modules.outbound.signing import OutboundLinkError, OutboundSigner

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

MAX_QUERY_BYTES: Final = 4096
NO_STORE: Final = {"Cache-Control": "no-store"}
_PARAMETERS: Final = ("exp", "sig", "u")  # sorted

_INVALID_TEXTS: Final = (
    (
        "fr",
        "Ce lien n’est pas valide ou a expiré. Revenez dans l’application et ouvrez-le à nouveau.",
    ),
    (
        "de",
        "Dieser Link ist ungültig oder abgelaufen. Bitte kehren Sie zur App zurück und"
        " öffnen Sie ihn erneut.",
    ),
    ("it", "Questo link non è valido o è scaduto. Torna all’app e aprilo di nuovo."),
    ("en", "This link is invalid or has expired. Please go back to the app and open it again."),
    ("ru", "Ссылка недействительна или устарела. Вернитесь в приложение и откройте её снова."),
)
_UNAVAILABLE_TEXTS: Final = (
    ("fr", "Ce lien ne peut pas être ouvert pour le moment. Réessayez dans une minute."),
    (
        "de",
        "Dieser Link kann gerade nicht geöffnet werden. Bitte versuchen Sie es in einer"
        " Minute erneut.",
    ),
    ("it", "Questo link non può essere aperto in questo momento. Riprova tra un minuto."),
    ("en", "This link cannot be opened right now. Please try again in a minute."),
    ("ru", "Сейчас ссылку открыть не удалось. Попробуйте ещё раз через минуту."),
)


def _page(texts: tuple[tuple[str, str], ...]) -> str:
    paragraphs = "\n".join(f'<p lang="{lang}">{text}</p>' for lang, text in texts)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="robots" content="noindex, nofollow">\n'
        "<title>Travel Assistant</title>\n</head>\n<body>\n"
        f"{paragraphs}\n</body>\n</html>\n"
    )


INVALID_PAGE: Final = _page(_INVALID_TEXTS)
UNAVAILABLE_PAGE: Final = _page(_UNAVAILABLE_TEXTS)


def _invalid(reason: str) -> HTMLResponse:
    logger.info("Outbound link refused (%s)", reason)
    return HTMLResponse(INVALID_PAGE, status_code=400, headers=NO_STORE)


def _parameters(raw_query: bytes) -> dict[str, str] | None:
    """``u``, ``exp`` and ``sig``, each exactly once and nothing else; ``None`` otherwise."""
    if len(raw_query) > MAX_QUERY_BYTES:
        return None
    try:
        pairs = parse_qsl(
            raw_query.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=len(_PARAMETERS),
        )
    except ValueError:  # UnicodeDecodeError included; also too many fields
        return None
    if tuple(sorted(name for name, _ in pairs)) != _PARAMETERS:
        return None
    return dict(pairs)


@router.get(OUT_PATH)
def outbound_redirect(request: Request) -> Response:
    state = request.app.state
    limits: RateLimits | None = getattr(state, "rate_limits", None)
    if limits is not None and limits.out_ip is not None:
        retry_after = limits.out_ip.hit(client_ip(request.scope, limits.trusted_proxies))
        if retry_after is not None:
            logger.info("Outbound link refused: rate limit exceeded (out_ip)")
            return HTMLResponse(
                UNAVAILABLE_PAGE,
                status_code=429,
                headers={**NO_STORE, "Retry-After": str(retry_after)},
            )

    signer: OutboundSigner | None = getattr(state, "outbound_signer", None)
    if signer is None:
        logger.warning("Outbound link refused: OUTBOUND_SIGNING_KEY is not configured")
        return HTMLResponse(UNAVAILABLE_PAGE, status_code=503, headers=NO_STORE)

    parameters = _parameters(request.scope.get("query_string", b""))
    if parameters is None:
        return _invalid("malformed")
    clock: Callable[[], float] = state.clock
    try:
        target = signer.verify(parameters["u"], parameters["exp"], parameters["sig"], now=clock())
    except OutboundLinkError as exc:
        return _invalid(exc.reason)

    logger.info("Outbound redirect to %s", urlsplit(target).netloc)
    return Response(status_code=302, headers={**NO_STORE, "Location": target})
