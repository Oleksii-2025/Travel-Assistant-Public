"""The shared signed redirect ``GET /out``.

* ``targets`` — the exact-host allowlist and the check of a target URL;
* ``signing`` — v1 HMAC-SHA256 signatures with ``OUTBOUND_SIGNING_KEY`` and a 24-hour TTL;
* ``links`` — absolute ``/out`` links for the Mini App (origin of ``MINIAPP_URL``);
* ``router`` — the public endpoint itself (outside ``/api/v1``).

Independent of Travelpayouts: no ``TRAVELPAYOUTS_*`` setting, ``trs`` or aviation marker
is read or added here. No seller-specific link format is built here either: callers pass
a complete target URL.
"""
