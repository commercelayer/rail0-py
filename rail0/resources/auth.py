"""Sign-In with Ethereum (EIP-4361)."""

from __future__ import annotations

import datetime
from typing import TypedDict, cast

from ..core.http import HttpClient
from ..crypto import PrivateKey, Signer, personal_sign, signer_address
from .types import Nonce, Session

# One statement per purpose, and the gateway binds each to its own endpoint: a login proof, which
# is handed out at every sign-in, cannot be replayed to register a wallet or to end the sessions.
LOGIN_STATEMENT = "Sign in to RAIL0"
WALLET_LINK_STATEMENT = "Add this wallet to your RAIL0 account"
REVOKE_ALL_STATEMENT = "Sign out of RAIL0 everywhere"
CLAIM_STATEMENT = "Claim this RAIL0 merchant account with this wallet"


class SiweProof(TypedDict):
    message: str
    signature: str


class SignupRequest(TypedDict):
    name: str
    """The account's name, at most 100 characters. Unique among accounts."""
    email: str
    """Where the link is sent."""
    address: str
    """The merchant's wallet: the claim must be signed by it."""


class SignupResult(TypedDict):
    status: str
    """Always ``check_your_email``, also when the email already has an account."""


class ClaimRequest(TypedDict):
    token: str
    """What follows ``#`` in the emailed link."""
    message: str
    """The signed EIP-4361 message, with ``CLAIM_STATEMENT``."""
    signature: str
    terms_version: str
    """The version of the terms the merchant accepted."""


class LogoutResult(TypedDict):
    revoked: bool


class RevokeAllResult(TypedDict):
    revoked_all: bool
    cutoff_at: str


def build_siwe_message(
    *,
    domain: str,
    address: str,
    uri: str,
    chain_id: int,
    nonce: str,
    statement: str = "",
    issued_at: str | None = None,
) -> str:
    """Build the EIP-4361 text exactly as the gateway parses it.

    Args:
        domain: host only, without port or scheme.
        address: EIP-55 checksummed: strict verifiers refuse a lowercase one.
        uri: its host must be ``domain``.
        chain_id: 1, or a chain the gateway has active.
        nonce: from ``auth.get_nonce``.
        statement: one line shown to the user. Without it, two blank lines precede ``URI:``.
        issued_at: ISO-8601, now by default.
    """
    if issued_at is None:
        now = datetime.datetime.now(datetime.UTC)
        issued_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return "\n".join(
        [
            f"{domain} wants you to sign in with your Ethereum account:",
            address,
            f"\n{statement}\n" if statement else "\n",
            f"URI: {uri}",
            "Version: 1",
            f"Chain ID: {chain_id}",
            f"Nonce: {nonce}",
            f"Issued At: {issued_at}",
        ]
    )


class AuthResource:
    def __init__(self, http: HttpClient) -> None:
        self._http = http

    def get_nonce(self) -> Nonce:
        """POST /auth/nonces: a single-use nonce."""
        return cast(Nonce, self._http.post("/auth/nonces", {}, key="nonce"))

    def verify(self, message: str, signature: str) -> Session:
        """POST /auth: exchange a signed message for a session.

        The token is also installed on this client, so every later call is authenticated. A
        server that relays a user's sign-in then carries that user's session: use a client per
        sign-in there. A failed verify leaves the current token untouched.

        ``account_id`` is None when the wallet belongs to no account (a buyer).
        """
        session = cast(
            Session,
            self._http.post("/auth", {"message": message, "signature": signature}, key="token"),
        )
        self._http.set_auth_token(session["token"])
        return session

    def login(self, private_key: PrivateKey | Signer, domain: str, chain_id: int = 1) -> Session:
        """Nonce, message, signature and ``verify`` in one call.

        Args:
            private_key: the wallet's key, or a ``Signer`` that holds it.
            domain: the gateway's host, e.g. ``"api.rail0.xyz"``.
            chain_id: 1, or a chain the gateway has active (422 ``siwe_chain_mismatch``).
        """
        proof = self._sign_proof(private_key, domain, chain_id, LOGIN_STATEMENT)
        return self.verify(proof["message"], proof["signature"])

    def prove_address(
        self, private_key: PrivateKey | Signer, domain: str, chain_id: int = 1
    ) -> SiweProof:
        """The proof ``wallets.create`` takes, signed with the key OF THE WALLET BEING ADDED.

        It does not sign this client in.
        """
        return self._sign_proof(private_key, domain, chain_id, WALLET_LINK_STATEMENT)

    def signup(self, params: SignupRequest) -> SignupResult:
        """POST /signup: ask for a merchant account. The gateway emails a link to claim it.

        It is sent without this client's session: with an operator's one the same route is an
        invite. 404 ``unknown_route`` where the gateway has sign-ups off.
        """
        return cast(SignupResult, self._http.post("/signup", params, anonymous=True))

    def claim(self, params: ClaimRequest) -> Session:
        """POST /claim: create the account with the emailed link and a proof by its wallet.

        The wallet is the one the sign-up named (422 ``signer_mismatch``). This client then
        holds the new session, as after ``verify``. A repeat with the same link signs in again.
        """
        session = cast(Session, self._http.post("/claim", params, key="token", anonymous=True))
        self._http.set_auth_token(session["token"])
        return session

    def claim_with_key(
        self,
        private_key: PrivateKey | Signer,
        domain: str,
        *,
        token: str,
        terms_version: str,
        chain_id: int = 1,
    ) -> Session:
        """Nonce, message, signature and ``claim`` in one call, as ``login`` does for ``verify``.

        ``private_key`` is the one of the wallet the sign-up named.
        """
        proof = self._sign_proof(private_key, domain, chain_id, CLAIM_STATEMENT)
        return self.claim(
            {
                "token": token,
                "message": proof["message"],
                "signature": proof["signature"],
                "terms_version": terms_version,
            }
        )

    def logout(self) -> LogoutResult:
        """POST /auth/logout: end the session of the token this client carries.

        ``revoked: False`` means that the token is STILL USABLE until it expires.
        """
        return cast(LogoutResult, self._http.post("/auth/logout", {}))

    def revoke(self, token: str) -> None:
        """POST /auth/revoke (RFC 7009): revoke a token you hold, whoever's client carries it.

        No session is needed. An expired or foreign token is accepted too, so the answer does
        not tell which tokens are live. On 503 ``token_store_unavailable`` the token is still
        usable: retry.
        """
        self._http.post("/auth/revoke", {"token": token}, expect=None)

    def revoke_all(
        self, private_key: PrivateKey | Signer, domain: str, chain_id: int = 1
    ) -> RevokeAllResult:
        """POST /auth/revoke_all: end EVERY session of an address, this client's included.

        For a key you no longer trust. It takes a fresh proof of the address, not a session.
        """
        proof = self._sign_proof(private_key, domain, chain_id, REVOKE_ALL_STATEMENT)
        return cast(RevokeAllResult, self._http.post("/auth/revoke_all", proof))

    def _sign_proof(
        self, private_key: PrivateKey | Signer, domain: str, chain_id: int, statement: str
    ) -> SiweProof:
        message = build_siwe_message(
            domain=domain.split(":")[0],  # the gateway matches the host alone
            address=signer_address(private_key),
            uri=f"http://{domain}",
            chain_id=chain_id,
            nonce=self.get_nonce()["nonce"],
            statement=statement,
        )
        return {"message": message, "signature": personal_sign(private_key, message)}
