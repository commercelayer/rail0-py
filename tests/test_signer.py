"""Keys held elsewhere: every function that takes a private key takes a signer too."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import coincurve
import pytest
import respx

from rail0 import (
    CLAIM_STATEMENT,
    REVOKE_ALL_STATEMENT,
    WALLET_LINK_STATEMENT,
    Rail0Client,
    RefusedToSignError,
    personal_sign,
    sign_payment,
    sign_payout_transaction,
    sign_refund,
    sign_transaction,
)

from .conftest import BASE

ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
OTHER = "0x9999999999999999999999999999999999999999"


def der(r: int, s: int) -> bytes:
    def integer(number: int) -> bytes:
        raw = number.to_bytes(number.bit_length() // 8 + 1, "big")
        return bytes([2, len(raw)]) + raw

    body = integer(r) + integer(s)
    return bytes([0x30, len(body)]) + body


def rs(r: int, s: int) -> bytes:
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


ANSWERS: dict[str, Callable[[int, int], bytes | str]] = {
    "der": der,
    "der, high s": lambda r, s: der(r, ORDER - s),
    "der, hex": lambda r, s: "0x" + der(r, ORDER - s).hex(),
    "r s": rs,
    "r s, high s": lambda r, s: rs(r, ORDER - s),
    # The recovery byte is not trusted: it is worked out again.
    "r s v": lambda r, s: rs(r, s) + b"\x63",
    "r s v, hex": lambda r, s: rs(r, s).hex() + "1b",
}


class Kms:
    """Holds the test key, and counts what it is asked."""

    def __init__(self, vectors: Any, answer: Callable[[int, int], Any] = der) -> None:
        self._key = coincurve.PrivateKey(bytes.fromhex(vectors["private_key"][2:]))
        self._answer = answer
        self.address: Any = vectors["address"].lower()
        self.calls = 0

    def sign_digest(self, digest: bytes, /) -> Any:
        assert len(digest) == 32
        self.calls += 1
        raw = self._key.sign_recoverable(digest, hasher=None)
        return self._answer(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:64], "big"))


@pytest.mark.parametrize("answer", ANSWERS.values(), ids=ANSWERS.keys())
def test_same_bytes_as_the_local_key(vectors: Any, answer: Any) -> None:
    kms, payment, v = Kms(vectors, answer), vectors["payment"], vectors["receive"]
    created = {**payment, "signing_payload": v["payload"]}
    assert sign_payment(kms, created, amount="1").to_hex() == v["signature"]
    refund = sign_refund(kms, created, payment=payment, amount="1")
    assert refund.to_hex() == v["signature"]
    assert personal_sign(kms, "hello") == personal_sign(vectors["private_key"], "hello")
    for op, tx in vectors["transactions"].items():
        amount = "0.5" if op in ("capture", "refund") else None
        raw = sign_transaction(tx["unsigned"], kms, payment=payment, operation=op, amount=amount)
        assert raw == tx["raw"]
    payout = vectors["payout"]["payout"]
    raw = sign_payout_transaction(payout["unsigned_transaction"], kms, payout=payout)
    assert raw == vectors["payout"]["raw"]
    assert kms.calls == 4 + len(vectors["transactions"])


def test_what_is_refused_never_reaches_the_signer(vectors: Any) -> None:
    kms, payment = Kms(vectors), vectors["payment"]
    void = vectors["transactions"]["void"]["unsigned"]
    with pytest.raises(RefusedToSignError, match="you asked to capture"):
        sign_transaction(void, kms, payment=payment, operation="capture", amount="1")
    with pytest.raises(RefusedToSignError, match="you asked for 2000000"):
        created = {**payment, "signing_payload": vectors["receive"]["payload"]}
        sign_payment(kms, created, amount="2")
    kms.address = OTHER
    with pytest.raises(RefusedToSignError, match="but the signing key is"):
        sign_transaction(void, kms, payment=payment, operation="void")
    assert kms.calls == 0


@pytest.mark.parametrize("address", [None, "", "0x12", 7])
def test_a_signer_without_an_address(vectors: Any, address: Any) -> None:
    kms = Kms(vectors)
    kms.address = address
    with pytest.raises(ValueError, match="the signer has no valid address"):
        personal_sign(kms, "hello")
    assert kms.calls == 0


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "",
        b"",
        "not hex",
        b"\x01" * 63,
        bytes(64),
        rs(1, ORDER),
        rs(ORDER, 1),
        der(1, 1) + b"\0",
        der(1, 1)[:-1],
        b"\x31" + der(1, 1)[1:],
        b"\x30\x06\x03\x01\x01\x02\x01\x01",
        b"\x30\x06\x02\x01\x01\x03\x01\x01",
        b"\x30\x06\x02\x01\x01\x02\x02\x01",
        b"\x30\x06\x02\x20\x01\x02\x01\x01",
        b"\x30\x03\x02\x01\x01",
    ],
)
def test_an_unusable_answer(vectors: Any, answer: Any) -> None:
    with pytest.raises(ValueError, match="^the signer returned no usable signature"):
        personal_sign(Kms(vectors, lambda r, s: answer), "hello")


def test_a_signature_of_something_else(vectors: Any) -> None:
    # What a service that hashes the digest again would answer, or one that uses another key.
    signature = coincurve.PrivateKey(b"\x01" * 32).sign(b"\x02" * 32, hasher=None)
    with pytest.raises(ValueError, match=f"is not one of {vectors['address']}$"):
        personal_sign(Kms(vectors, lambda r, s: signature), "hello")
    # An r that is the x of no point: there is no key to compare.
    with pytest.raises(ValueError, match="is not one of"):
        personal_sign(Kms(vectors, lambda r, s: rs(5, 1)), "hello")


def test_the_error_of_the_signer_is_not_hidden(vectors: Any) -> None:
    def denied(r: int, s: int) -> bytes:
        raise PermissionError("kms:Sign")

    with pytest.raises(PermissionError, match="kms:Sign"):
        personal_sign(Kms(vectors, denied), "hello")


@respx.mock
def test_sessions(client: Rail0Client, vectors: Any) -> None:
    kms, key, host = Kms(vectors), vectors["private_key"], "api.rail0.xyz"
    respx.post(f"{BASE}/auth/nonces").respond(json={"nonce": "abc12345"})
    login = respx.post(f"{BASE}/auth").respond(json={"token": "jwt", "account_id": None})
    claim = respx.post(f"{BASE}/claim").respond(json={"token": "jwt2"})
    revoke = respx.post(f"{BASE}/auth/revoke_all").respond(
        json={"revoked_all": True, "cutoff_at": "x"}
    )

    assert client.auth.login(kms, host)["token"] == "jwt"
    client.auth.claim_with_key(kms, host, token="t", terms_version="1")
    client.auth.revoke_all(kms, host)
    proof = client.auth.prove_address(kms, host)
    assert WALLET_LINK_STATEMENT in proof["message"]
    for route, statement in ((login, ""), (claim, CLAIM_STATEMENT), (revoke, REVOKE_ALL_STATEMENT)):
        sent = json.loads(route.calls.last.request.content)
        assert sent["message"].split("\n")[1] == vectors["address"]  # checksummed
        assert statement in sent["message"]
        assert sent["signature"] == personal_sign(key, sent["message"])


@respx.mock
def test_payouts(client: Rail0Client, vectors: Any) -> None:
    payout, sent = vectors["payout"]["payout"], {"signed_transaction": vectors["payout"]["raw"]}
    respx.post(f"{BASE}/payouts/prepare").respond(json=payout)
    submit = respx.post(f"{BASE}/payouts/po1/submit").respond(202, json={"id": "po1"})
    kms = Kms(vectors)
    client.payouts.prepare_and_submit({"destination_id": "d1", "amount": "11"}, kms, decimals=6)
    client.payouts.sign_and_submit(payout, kms)
    assert [json.loads(call.request.content) for call in submit.calls] == [sent, sent]
