"""Hex, Keccak-256 and secp256k1 primitives shared by the signers and the checks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

import coincurve
from Crypto.Hash import keccak

PrivateKey = str | bytes
"""32 bytes, raw or as exactly 64 hex digits with or without ``0x``."""

_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


class Signer(Protocol):
    """A key held elsewhere: a KMS, an HSM, a remote signer.

    It goes wherever this SDK takes a private key. The checks run first, so what fails them never
    reaches it, and every signature it returns is checked against ``address``.
    """

    @property
    def address(self) -> str:
        """The address of the key, any case."""
        ...

    def sign_digest(self, digest: bytes, /) -> bytes | str:
        """Sign these 32 bytes AS THEY ARE: they are already hashed.

        Return DER (what a KMS answers), r ‖ s or r ‖ s ‖ v, as bytes or hex. The recovery id and
        the low s are worked out by the SDK.
        """
        ...


@dataclass(frozen=True)
class Signature:
    """A recoverable secp256k1 signature."""

    v: int
    """27 or 28."""
    r: str
    """0x and 64 hex digits."""
    s: str
    """0x and 64 hex digits."""

    def to_hex(self) -> str:
        """The 65-byte ``0x`` r ‖ s ‖ v string ``payments.sign`` and the refund prepare take."""
        return f"{self.r}{self.s[2:]}{self.v:02x}"


def keccak256(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def strip_hex(text: str) -> str:
    """Trim, lowercase and drop a ``0x`` / ``0X`` prefix.

    The one normalization of the package: the bytes that get signed are the bytes that were
    checked.
    """
    return text.strip().lower().removeprefix("0x")


def hex_to_bytes(text: str) -> bytes:
    """Decode hex strictly: an odd length or a non-hex character raises ValueError."""
    raw = strip_hex(text)
    if len(raw) % 2 or not re.fullmatch(r"[0-9a-f]*", raw):
        raise ValueError("invalid hex string")
    return bytes.fromhex(raw)


def is_address(value: object) -> bool:
    """0x and 40 hex digits, any case: the checksum is not enforced."""
    return isinstance(value, str) and bool(re.fullmatch(r"0[xX][0-9a-fA-F]{40}", value.strip()))


def _key(private_key: object) -> coincurve.PrivateKey:
    """The one decoder of every function that takes a key. Its errors never quote the key."""
    if isinstance(private_key, str):
        match = re.fullmatch(r"(?:0x)?([0-9a-fA-F]{64})", private_key)
        raw = bytes.fromhex(match[1]) if match else b""
    else:
        raw = bytes(private_key) if isinstance(private_key, (bytes, bytearray)) else b""
    if len(raw) != 32:
        raise ValueError("a private key is 32 bytes: 64 hex digits, with or without 0x")
    return coincurve.PrivateKey(raw)


def sign_digest(signer: PrivateKey | Signer, digest: bytes) -> Signature:
    """Sign a 32-byte digest, low s. A local key is deterministic (RFC 6979)."""
    external = _external(signer)
    if external is None:
        return _signature(_key(signer).sign_recoverable(digest, hasher=None))
    address = signer_address(external)
    r, s = _parse_signature(external.sign_digest(digest))
    compact = r.to_bytes(32, "big") + min(s, _ORDER - s).to_bytes(32, "big")
    for recovery in (b"\0", b"\1"):
        try:
            public = coincurve.PublicKey.from_signature_and_message(
                compact + recovery, digest, hasher=None
            )
        except Exception:  # no point for this recovery id
            continue
        if _address_of(public) == address:
            return _signature(compact + recovery)
    raise ValueError(f"the signature returned by the signer is not one of {address}")


def _signature(raw: bytes) -> Signature:
    """From r ‖ s ‖ recovery id."""
    return Signature(v=raw[64] + 27, r=f"0x{raw[:32].hex()}", s=f"0x{raw[32:64].hex()}")


def _external(signer: PrivateKey | Signer) -> Signer | None:
    """The signer, or None for a key: what is neither goes to the key decoder, for its error."""
    if isinstance(signer, (str, bytes, bytearray)) or not hasattr(signer, "sign_digest"):
        return None
    return signer


def _parse_signature(answer: bytes | str) -> tuple[int, int]:
    try:
        raw = hex_to_bytes(answer) if isinstance(answer, str) else bytes(answer)
        r, s = (raw[:32], raw[32:64]) if len(raw) in (64, 65) else _parse_der(raw)
        pair = int.from_bytes(r, "big"), int.from_bytes(s, "big")
        if all(0 < number < _ORDER for number in pair):
            return pair
    except (ValueError, TypeError, IndexError):
        pass
    # Without the answer in it: it may be anything.
    raise ValueError("the signer returned no usable signature: expected DER, r ‖ s or r ‖ s ‖ v")


def _parse_der(raw: bytes) -> tuple[bytes, bytes]:
    """SEQUENCE { INTEGER r, INTEGER s }, nothing before or after."""
    size = raw[3]
    r, rest = raw[4 : 4 + size], raw[4 + size :]
    s = rest[2:]
    if raw[0] != 0x30 or raw[1] != len(raw) - 2 or raw[2] != 0x02 or len(r) != size:
        raise ValueError("not DER")
    if rest[0] != 0x02 or rest[1] != len(s):
        raise ValueError("not DER")
    return r, s


def signer_address(signer: PrivateKey | Signer) -> str:
    """The EIP-55 checksummed address of a key or of a signer."""
    if _external(signer) is None:
        return _address_of(_key(signer).public_key)
    address = getattr(signer, "address", None)
    if not isinstance(address, str) or not is_address(address):
        raise ValueError("the signer has no valid address")
    return checksum_address(address)


def address_from_private_key(private_key: PrivateKey) -> str:
    """The EIP-55 checksummed address a private key signs as."""
    return _address_of(_key(private_key).public_key)


def _address_of(public_key: coincurve.PublicKey) -> str:
    public = public_key.format(compressed=False)  # 0x04 ‖ X ‖ Y
    return checksum_address(keccak256(public[1:])[12:].hex())


def checksum_address(address: str) -> str:
    """The EIP-55 spelling of an address."""
    lower = strip_hex(address)
    checksum = keccak256(lower.encode()).hex()
    return "0x" + "".join(
        c.upper() if int(h, 16) >= 8 else c for c, h in zip(lower, checksum, strict=False)
    )


def personal_sign(private_key: PrivateKey | Signer, message: str) -> str:
    """EIP-191 personal_sign. Returns the 65-byte signature as 0x hex."""
    raw = message.encode()
    prefix = f"\x19Ethereum Signed Message:\n{len(raw)}".encode()
    return sign_digest(private_key, keccak256(prefix + raw)).to_hex()
