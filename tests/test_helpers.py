from __future__ import annotations

from typing import Any

import pytest

from rail0 import (
    DISPUTE_CLOSE_REASONS,
    DISPUTE_OPEN_REASONS,
    chain_info,
    describe_error,
    eip2612_tokens,
    eip3009_tokens,
    expected_webhook_signature,
    format_amount,
    lookup_dispute_reason,
    stablecoins,
    to_base_units,
    verify_webhook_signature,
)
from rail0.crypto import checksum_address


def test_to_base_units() -> None:
    assert to_base_units("1.50", 6) == "1500000"
    assert to_base_units(" 0.000001 ", 6) == "1"
    assert to_base_units("0", 6) == to_base_units("0.0", 6) == "0"
    assert to_base_units("12", 0) == "12"
    assert to_base_units("10.50000000", 6) == "10500000"
    assert to_base_units("1.000", 0) == "1"
    for bad in ("", "-1", "1.", ".5", "1e3", "1,5", "٣", "10.5000001"):
        with pytest.raises(ValueError):
            to_base_units(bad, 6)
    with pytest.raises(ValueError):
        to_base_units("1", -1)


def test_format_amount() -> None:
    assert format_amount("1500000", 6) == "1.5"
    assert format_amount("1", 6) == "0.000001"
    assert format_amount("2000000", 6) == "2"
    assert format_amount("0", 6) == "0"
    assert format_amount("15", 0) == "15"
    assert format_amount("n/a", 6) == "n/a"


def test_webhook_signature_during_a_rotation(vectors: Any) -> None:
    v = vectors["webhook"]
    body, timestamp, new = v["body"], v["timestamp"], v["secret"]
    previous = expected_webhook_signature(body, timestamp, "old")

    def ok(
        secret: str, previous_signature: str | None = previous, now: int = int(timestamp)
    ) -> bool:
        return verify_webhook_signature(
            body=body,
            signature=v["signature"],
            previous_signature=previous_signature,
            timestamp=timestamp,
            secret=secret,
            now=now,
        )

    assert ok(new) and ok("old")
    assert not ok("other")
    assert not ok("old", None) and not ok("old", "è")
    assert not ok("old", now=int(timestamp) + 301)


def test_webhook_signature(vectors: Any) -> None:
    v = vectors["webhook"]
    now = int(v["timestamp"])

    def ok(**changes: Any) -> bool:
        args = {k: v[k] for k in ("body", "signature", "timestamp", "secret")}
        return verify_webhook_signature(**{**args, "now": now, **changes})

    assert expected_webhook_signature(v["body"], v["timestamp"], v["secret"]) == v["signature"]
    assert ok()
    assert ok(body=v["body"].encode())
    assert ok(signature=v["signature"].upper())
    assert ok(timestamp=now, now=now + 300) and ok(now=now - 300)
    for changes in (
        {"now": now + 301},
        {"now": now - 301},
        {"body": v["body"] + " "},
        {"secret": ""},
        {"secret": "other"},
        {"signature": None},
        {"signature": "è"},
        {"timestamp": None},
        {"timestamp": "soon"},
    ):
        assert not ok(**changes), changes


def test_dispute_reasons() -> None:
    first = DISPUTE_OPEN_REASONS[0]
    assert lookup_dispute_reason(first.code, "open") == first
    assert lookup_dispute_reason(first.bytes32.upper().replace("0X", "0x"), "open") == first
    assert lookup_dispute_reason(first.code, "close") is None
    assert lookup_dispute_reason("other", "open") != lookup_dispute_reason("other", "close")
    assert lookup_dispute_reason("full_refund", "close")
    assert "full_refund" not in [r.code for r in DISPUTE_CLOSE_REASONS]
    assert lookup_dispute_reason("0x" + "0" * 64, "open") is None
    assert lookup_dispute_reason(None, "open") is None


def test_stablecoins() -> None:
    assert chain_info("nope") is None
    ids = {name: chain.chain_id for name, chain in stablecoins.items()}
    assert ids["arc-testnet"] == 5042002
    assert ids["arc"] == 5042
    assert "USDC" in eip3009_tokens("arc-testnet")
    assert all(t.eip2612 for t in eip2612_tokens("base").values())
    assert {s: (t.address, t.decimals) for s, t in eip3009_tokens("arc").items()} == {
        "USDC": ("0x3600000000000000000000000000000000000000", 6),
        "EURC": ("0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1", 6),
    }
    assert len(set(ids.values())) == len(ids)


def test_stablecoin_addresses_are_checksummed() -> None:
    celo = stablecoins["celo"].tokens["USDC"].address
    assert celo.lower() == "0xceba9300f2b948710d2653dd7b07f33a8b32118c"
    for name, chain in stablecoins.items():
        for symbol, token in chain.tokens.items():
            assert token.address == checksum_address(token.address), (name, symbol)


def test_hints() -> None:
    for code in (
        "account_required",
        "default_payment_method",
        "fee_changed",
        "foreign_transaction_hash",
        "invalid_payment_windows",
        "invalid_token",
        "missing_authorization",
        "payout_fee_above_prepared",
        "token_expired",
        "token_revoked",
        # The onboarding codes of auth.signup and auth.claim.
        "account_email_taken",
        "account_name_taken",
        "account_wallet_taken",
        "email_domain_not_allowed",
        "email_provider_not_configured",
        "onboarding_link_expired",
        "onboarding_link_invalid",
        "onboarding_link_superseded",
        "onboarding_unavailable",
        "terms_required",
    ):
        assert describe_error(code), code
    assert "`payout_id`" in (describe_error("payout_in_progress") or "")
    assert describe_error("not_payee")
    assert describe_error("nope") is None and describe_error(None) is None
