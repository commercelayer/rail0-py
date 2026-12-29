from __future__ import annotations

import json
from typing import Any

import pytest
import respx

from rail0 import (
    CLAIM_STATEMENT,
    LOGIN_STATEMENT,
    REVOKE_ALL_STATEMENT,
    WALLET_LINK_STATEMENT,
    Rail0ApiError,
    Rail0Client,
    UnexpectedResponseError,
    build_siwe_message,
    personal_sign,
)

from .conftest import BASE


def test_message_matches_the_typescript_sdk(vectors: Any) -> None:
    def build(statement: str = "") -> str:
        return build_siwe_message(
            domain="api.rail0.xyz",
            address=vectors["address"],
            uri="http://api.rail0.xyz",
            chain_id=1,
            nonce="abc12345",
            statement=statement,
            issued_at="2026-01-01T00:00:00Z",
        )

    assert build() == vectors["siwe"]["plain"]
    assert build(LOGIN_STATEMENT) == vectors["siwe"]["login"]


@respx.mock
def test_login_installs_the_token(client: Rail0Client, vectors: Any) -> None:
    respx.post(f"{BASE}/auth/nonces").respond(json={"nonce": "abc12345"})
    auth = respx.post(f"{BASE}/auth").respond(json={"token": "jwt", "account_id": None})
    health = respx.get(f"{BASE}/health").respond(json={})

    session = client.auth.login(vectors["private_key"], "localhost:3000", 84532)
    assert session["account_id"] is None

    sent = json.loads(auth.calls.last.request.content)
    lines = sent["message"].split("\n")
    # The host alone in the domain, the port only in the URI.
    assert lines[0] == "localhost wants you to sign in with your Ethereum account:"
    assert lines[1] == vectors["address"]
    assert lines[3] == LOGIN_STATEMENT
    assert "URI: http://localhost:3000" in lines
    assert "Chain ID: 84532" in lines
    assert sent["signature"] == personal_sign(vectors["private_key"], sent["message"])

    client.health.get()
    assert health.calls.last.request.headers["authorization"] == "Bearer jwt"


@respx.mock
def test_a_failed_verify_keeps_the_current_token(client: Rail0Client) -> None:
    client.set_auth_token("old")
    route = respx.post(f"{BASE}/auth").respond(401, json={"code": "invalid_nonce"})
    for _ in range(2):
        with pytest.raises(Rail0ApiError):
            client.auth.verify("m", "s")
    assert route.calls.last.request.headers["authorization"] == "Bearer old"


@respx.mock
def test_other_proofs_have_their_own_statement(client: Rail0Client, vectors: Any) -> None:
    respx.post(f"{BASE}/auth/nonces").respond(json={"nonce": "abc12345"})
    proof = client.auth.prove_address(vectors["private_key"], "api.rail0.xyz")
    assert WALLET_LINK_STATEMENT in proof["message"]

    route = respx.post(f"{BASE}/auth/revoke_all").respond(
        json={"revoked_all": True, "cutoff_at": "x"}
    )
    assert client.auth.revoke_all(vectors["private_key"], "api.rail0.xyz")["revoked_all"]
    assert REVOKE_ALL_STATEMENT in json.loads(route.calls.last.request.content)["message"]


@respx.mock
def test_an_answer_without_a_token_keeps_the_current_one(client: Rail0Client) -> None:
    client.set_auth_token("old")
    claim: Any = {"token": "t", "message": "m", "signature": "s", "terms_version": "1"}
    health = respx.get(f"{BASE}/health").respond(json={})
    respx.post(f"{BASE}/auth").respond(json={"token": None})
    respx.post(f"{BASE}/claim").respond(json={"address": "0x"})
    with pytest.raises(UnexpectedResponseError, match="has no token"):
        client.auth.verify("m", "s")
    with pytest.raises(UnexpectedResponseError, match="has no token"):
        client.auth.claim(claim)
    client.health.get()
    assert health.calls.last.request.headers["authorization"] == "Bearer old"


@respx.mock
def test_signup_is_sent_without_the_session() -> None:
    route = respx.post(f"{BASE}/signup").respond(202, json={"status": "check_your_email"})
    # The caller's own header, and the session's: neither may turn the sign-up into an invite.
    client = Rail0Client(BASE, headers={"AUTHORIZATION": "Bearer own", "X-A": "1"})
    params: Any = {"name": "Shop", "email": "a@b.c", "address": "0xa"}
    for token in (None, "operator"):
        if token:
            client.set_auth_token(token)
        assert client.auth.signup(params) == {"status": "check_your_email"}
        request = route.calls.last.request
        assert "authorization" not in request.headers
        assert request.headers["x-a"] == "1"
        assert json.loads(request.content) == params


@respx.mock
def test_claim_with_key_installs_the_session(client: Rail0Client, vectors: Any) -> None:
    client.set_auth_token("old")
    respx.post(f"{BASE}/auth/nonces").respond(json={"nonce": "abc12345"})
    claim = respx.post(f"{BASE}/claim").respond(201, json={"token": "jwt", "account_id": "a"})
    health = respx.get(f"{BASE}/health").respond(json={})
    session = client.auth.claim_with_key(
        vectors["private_key"], "api.rail0.xyz", token="link", terms_version="2026-01"
    )
    assert session["account_id"] == "a"
    request = claim.calls.last.request
    assert "authorization" not in request.headers
    sent = json.loads(request.content)
    assert sorted(sent) == ["message", "signature", "terms_version", "token"]
    assert (sent["token"], sent["terms_version"]) == ("link", "2026-01")
    assert sent["message"].split("\n")[3] == CLAIM_STATEMENT
    assert CLAIM_STATEMENT == "Claim this RAIL0 merchant account with this wallet"
    assert sent["signature"] == personal_sign(vectors["private_key"], sent["message"])
    client.health.get()
    assert health.calls.last.request.headers["authorization"] == "Bearer jwt"
