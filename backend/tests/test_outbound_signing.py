"""V1 signatures of ``/out`` links (HMAC-SHA256, 24-hour TTL)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging

import pytest

from app.core.config import load_settings
from app.modules.outbound.signing import (
    LINK_TTL,
    MAX_TTL,
    OutboundLinkError,
    OutboundLinkErrorReason,
    OutboundSigner,
    outbound_signer_from_settings,
)
from tests.fakes import FAKE_SECRETS

KEY = FAKE_SECRETS["outbound_signing_key"]
OTHER_KEY = "fake-other-outbound-signing-key-for-tests-0020"
NOW = 1_800_000_000
TARGET = "https://www.sbb.ch/en?from=a&to=b"

R = OutboundLinkErrorReason


def reference_sig(u: str, exp: str, *, key: str = KEY, prefix: str = "out.v1") -> str:
    """An independent implementation of the documented v1 format."""
    message = (prefix + "\n" + u + "\n" + exp).encode("utf-8")
    digest = hmac.new(key.encode("utf-8"), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


@pytest.fixture
def signer() -> OutboundSigner:
    return OutboundSigner(KEY)


def refused(signer: OutboundSigner, u: object, exp: object, sig: object, now: float = NOW) -> R:
    with pytest.raises(OutboundLinkError) as excinfo:
        signer.verify(u, exp, sig, now=now)
    return excinfo.value.reason


# --- signing ------------------------------------------------------------------------------


def test_ttl_is_24_hours() -> None:
    assert LINK_TTL == MAX_TTL == 86_400


def test_sign_follows_the_documented_v1_format(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW + 0.9)

    assert signed.u == TARGET
    assert signed.exp == NOW + LINK_TTL  # whole seconds
    assert signed.sig == reference_sig(TARGET, str(NOW + LINK_TTL))
    assert len(signed.sig) == 43
    assert "=" not in signed.sig
    assert signed.sig not in repr(signed)


def test_a_signed_link_verifies(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW)

    assert signer.verify(signed.u, str(signed.exp), signed.sig, now=NOW) == TARGET
    assert signer.verify(signed.u, str(signed.exp), signed.sig, now=signed.exp - 1) == TARGET


@pytest.mark.parametrize(
    "url", ["https://evil.example/", "http://www.sbb.ch/", "https://www.sbb.ch@evil.example/"]
)
def test_only_allowlisted_targets_can_be_signed(signer: OutboundSigner, url: str) -> None:
    with pytest.raises(OutboundLinkError) as excinfo:
        signer.sign(url, now=NOW)

    assert excinfo.value.reason is R.INVALID_TARGET
    assert url not in str(excinfo.value)


# --- forged signatures ---------------------------------------------------------------------


def test_signature_with_another_key_is_refused(signer: OutboundSigner) -> None:
    exp = str(NOW + 60)
    assert refused(signer, TARGET, exp, reference_sig(TARGET, exp, key=OTHER_KEY)) is (
        R.SIGNATURE_MISMATCH
    )


@pytest.mark.parametrize("prefix", ["out.v2", "out.v0", "v1", "", "OUT.V1"])
def test_signature_with_another_version_prefix_is_refused(
    signer: OutboundSigner, prefix: str
) -> None:
    exp = str(NOW + 60)
    assert refused(signer, TARGET, exp, reference_sig(TARGET, exp, prefix=prefix)) is (
        R.SIGNATURE_MISMATCH
    )


def test_signature_over_another_layout_is_refused(signer: OutboundSigner) -> None:
    exp = str(NOW + 60)
    digest = hmac.new(KEY.encode(), f"out.v1\n{exp}\n{TARGET}".encode(), hashlib.sha256).digest()
    swapped = base64.urlsafe_b64encode(digest).decode().rstrip("=")

    assert refused(signer, TARGET, exp, swapped) is R.SIGNATURE_MISMATCH


def test_tampering_with_any_parameter_is_refused(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW)
    exp = str(signed.exp)
    flipped = ("A" if signed.sig[0] != "A" else "B") + signed.sig[1:]

    assert refused(signer, TARGET + "x", exp, signed.sig) is R.SIGNATURE_MISMATCH
    assert refused(signer, "https://www.sbb.ch/", exp, signed.sig) is R.SIGNATURE_MISMATCH
    assert refused(signer, TARGET, str(signed.exp + 1), signed.sig) is R.SIGNATURE_MISMATCH
    assert refused(signer, TARGET, str(signed.exp - 1), signed.sig) is R.SIGNATURE_MISMATCH
    assert refused(signer, TARGET, exp, flipped) is R.SIGNATURE_MISMATCH
    assert refused(signer, TARGET, exp, "A" * 43) is R.SIGNATURE_MISMATCH


def test_non_canonical_signature_spelling_is_refused(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(signed.sig[-1])
    # The last character carries 2 unused bits: another value decodes to the same bytes.
    other = alphabet[(last & ~0b11) | ((last + 1) & 0b11)]

    assert refused(signer, TARGET, str(signed.exp), signed.sig[:-1] + other) is (
        R.SIGNATURE_MISMATCH
    )


# --- expiry and maximum TTL ----------------------------------------------------------------


def test_expired_links_are_refused(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW)
    exp = str(signed.exp)

    assert refused(signer, TARGET, exp, signed.sig, now=signed.exp) is R.EXPIRED
    assert refused(signer, TARGET, exp, signed.sig, now=signed.exp + 0.001) is R.EXPIRED
    assert refused(signer, TARGET, exp, signed.sig, now=signed.exp + 10**6) is R.EXPIRED


def test_a_validly_signed_expiry_beyond_the_maximum_ttl_is_refused(
    signer: OutboundSigner,
) -> None:
    exactly = str(NOW + MAX_TTL)
    beyond = str(NOW + MAX_TTL + 1)
    far = str(NOW + 365 * 86_400)

    assert signer.verify(TARGET, exactly, reference_sig(TARGET, exactly), now=NOW) == TARGET
    assert refused(signer, TARGET, beyond, reference_sig(TARGET, beyond)) is R.TTL_EXCEEDED
    assert refused(signer, TARGET, far, reference_sig(TARGET, far)) is R.TTL_EXCEEDED
    big = "9" * 19
    assert refused(signer, TARGET, big, reference_sig(TARGET, big)) is R.TTL_EXCEEDED


def test_a_shorter_signer_ttl_is_allowed_but_never_a_longer_one() -> None:
    short = OutboundSigner(KEY, ttl=60)

    assert short.sign(TARGET, now=NOW).exp == NOW + 60
    with pytest.raises(OutboundLinkError) as excinfo:
        OutboundSigner(KEY, ttl=MAX_TTL + 1)
    assert excinfo.value.reason is R.CONFIGURATION


# --- allowlist checked again on verification -----------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/",
        "http://www.sbb.ch/",
        "https://www.sbb.ch@evil.example/",
        "https://www.sbb.ch:443/",
        "https://WWW.SBB.CH/",
    ],
)
def test_a_validly_signed_target_off_the_allowlist_is_refused(
    signer: OutboundSigner, url: str
) -> None:
    exp = str(NOW + 60)

    assert refused(signer, url, exp, reference_sig(url, exp)) is R.INVALID_TARGET


# --- malformed parameters ------------------------------------------------------------------


@pytest.mark.parametrize(
    "exp",
    ["", "0", "0123", "-5", "+5", " 5", "5 ", "1.5", "1e9", "0x10", "١٢٣", "9" * 20, "abc"],
)
def test_malformed_expiry_is_refused(signer: OutboundSigner, exp: str) -> None:
    assert refused(signer, TARGET, exp, reference_sig(TARGET, exp)) is R.MALFORMED


@pytest.mark.parametrize(
    "sig_change",
    [
        lambda s: s + "=",
        lambda s: s[:-1],
        lambda s: s + "A",
        lambda s: s.replace(s[0], "+", 1),
        lambda s: s.replace(s[0], "/", 1),
        lambda s: s.replace(s[0], "é", 1),
        lambda s: "",
    ],
)
def test_malformed_signature_is_refused(signer: OutboundSigner, sig_change: object) -> None:
    signed = signer.sign(TARGET, now=NOW)
    sig = sig_change(signed.sig)  # type: ignore[operator]

    assert refused(signer, TARGET, str(signed.exp), sig) is R.MALFORMED


def test_malformed_target_is_refused(signer: OutboundSigner) -> None:
    exp = str(NOW + 60)
    too_long = "https://www.sbb.ch/" + "a" * 2048
    non_ascii = "https://www.sbb.ch/é"

    assert refused(signer, too_long, exp, reference_sig(too_long, exp)) is R.MALFORMED
    assert refused(signer, non_ascii, exp, reference_sig(non_ascii, exp)) is R.MALFORMED
    assert refused(signer, "", exp, reference_sig("", exp)) is R.MALFORMED


@pytest.mark.parametrize(
    ("u", "exp", "sig"),
    [(None, "1", "A" * 43), (TARGET, 1, "A" * 43), (TARGET, "1", None), ([TARGET], "1", "x")],
)
def test_non_string_parameters_are_refused(
    signer: OutboundSigner, u: object, exp: object, sig: object
) -> None:
    assert refused(signer, u, exp, sig) is R.MALFORMED


# --- configuration -------------------------------------------------------------------------


@pytest.mark.parametrize("key", [None, "", " " * 40, "short-key", "x" * 31])
def test_missing_or_weak_key_is_a_configuration_error(key: str | None) -> None:
    with pytest.raises(OutboundLinkError) as excinfo:
        OutboundSigner(key)

    assert excinfo.value.reason is R.CONFIGURATION
    if key and key.strip():
        assert key not in str(excinfo.value)


@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, MAX_TTL + 1])
def test_invalid_ttl_is_a_configuration_error(ttl: object) -> None:
    with pytest.raises(OutboundLinkError) as excinfo:
        OutboundSigner(KEY, ttl=ttl)  # type: ignore[arg-type]

    assert excinfo.value.reason is R.CONFIGURATION


@pytest.mark.parametrize("now", [float("nan"), float("inf"), True, "1800000000"])
def test_invalid_clock_is_a_configuration_error(signer: OutboundSigner, now: object) -> None:
    with pytest.raises(OutboundLinkError) as excinfo:
        signer.sign(TARGET, now=now)  # type: ignore[arg-type]
    assert excinfo.value.reason is R.CONFIGURATION


def test_key_and_signatures_never_appear_in_repr_or_errors(signer: OutboundSigner) -> None:
    signed = signer.sign(TARGET, now=NOW)

    assert KEY not in repr(signer)
    with pytest.raises(OutboundLinkError) as excinfo:
        signer.verify(TARGET + "x", str(signed.exp), signed.sig, now=NOW)
    message = str(excinfo.value)
    assert signed.sig not in message
    assert TARGET not in message
    assert KEY not in message


# --- from settings: independent of Travelpayouts ---------------------------------------------


def test_signer_needs_only_the_outbound_signing_key() -> None:
    settings = load_settings(_env_file=None, app_env="production", outbound_signing_key=KEY)

    assert settings.travelpayouts_api_token is None
    assert settings.travelpayouts_marker is None
    signer = outbound_signer_from_settings(settings)
    assert signer is not None
    signed = signer.sign(TARGET, now=NOW)
    assert signer.verify(TARGET, str(signed.exp), signed.sig, now=NOW) == TARGET


def test_travelpayouts_settings_do_not_change_signatures() -> None:
    plain = outbound_signer_from_settings(load_settings(_env_file=None, outbound_signing_key=KEY))
    with_tp = outbound_signer_from_settings(
        load_settings(
            _env_file=None,
            outbound_signing_key=KEY,
            travelpayouts_marker="fake-marker-0007",
            travelpayouts_api_token=FAKE_SECRETS["travelpayouts_api_token"],
        )
    )

    assert plain is not None and with_tp is not None
    assert plain.sign(TARGET, now=NOW) == with_tp.sign(TARGET, now=NOW)


@pytest.mark.parametrize("key", [None, "short-dev-key"])
def test_signer_is_disabled_without_a_usable_key(
    key: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    settings = load_settings(_env_file=None, outbound_signing_key=key)

    with caplog.at_level(logging.WARNING):
        assert outbound_signer_from_settings(settings) is None

    assert "OUTBOUND_SIGNING_KEY" in caplog.text
    if key:
        assert key not in caplog.text
