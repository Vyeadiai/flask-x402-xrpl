"""Signed invoice ids - the server remembers nothing.

An invoice id looks like this:

    /api/joke::v1.9F2C4A1B7E3D5C60.1798700000.4D1E...(32 hex)
    ^ route    ^ver ^ nonce          ^ expires   ^ signature

The signature is an HMAC-SHA256 made with a secret only the server knows,
over everything that matters: the route, the exact price, the currency,
the issuer, the merchant wallet, the network, the nonce and the expiry.

Change any of those and the signature no longer matches. Nobody without
the secret can make a valid one. So the server can tell a real invoice
from a fake one by recomputing the signature - no list, no database,
nothing lost on a restart, and every server sharing the secret agrees.

The payer library writes the invoice id on-chain as the payment's Memo,
so the signature travels with the payment and can be re-checked straight
off the ledger at any time later (the dashboard and receipts do exactly
that).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

INVOICE_ID_SEPARATOR = "::"
INVOICE_VERSION = "v1"
SIGNATURE_HEX_CHARS = 32  # 128 bits of HMAC-SHA256 - far past guessable
NONCE_HEX_CHARS = 16  # 64 random bits - makes every invoice id unique
MIN_SECRET_BYTES = 16


class InvalidInvoice(ValueError):
    """Raised for any invoice id that isn't one this server signed."""


@dataclass(frozen=True)
class Price:
    """What a route charges, in the exact shape the ledger reports it back."""

    amount: str  # drops for XRP, decimal value string for an issued currency
    asset: str  # "XRP", a 3-char code, or a 40-hex currency code
    issuer: str | None = None

    def canonical(self) -> str:
        """One spelling per price, so "0.00001", "1e-5" and "0.000010" all
        sign the same. Without this, the ledger's own formatting of the
        delivered amount could stop a real payment from matching."""
        asset = canonical_asset(self.asset)
        if asset == "XRP":
            return f"XRP|{int(self.amount)}|"
        return f"{asset}|{canonical_decimal(self.amount)}|{self.issuer or ''}"


@dataclass(frozen=True)
class ParsedInvoice:
    route: str
    nonce: str
    expires_at: int
    signature: str
    raw: str


def canonical_decimal(value: str) -> str:
    try:
        d = Decimal(str(value))
    except InvalidOperation as e:
        raise InvalidInvoice(f"not a number: {value!r}") from e
    if not d.is_finite():
        raise InvalidInvoice(f"not a finite number: {value!r}")
    text = format(d.normalize(), "f")
    return "0" if text in ("-0", "") else text


def canonical_asset(asset: str) -> str:
    a = str(asset or "XRP").strip()
    if a.upper() == "XRP":
        return "XRP"
    if len(a) == 40:
        bytes.fromhex(a)  # raises ValueError if it isn't hex
        return a.upper()
    if len(a) == 3:
        return a.upper()
    raise InvalidInvoice(f"unsupported currency code: {asset!r} (use 3 chars or 40-hex)")


def price_from_ledger_amount(delivered) -> Price:
    """The ledger reports XRP as a drops string and issued currencies as
    {currency, issuer, value}. Turn either into a Price."""
    if isinstance(delivered, str):
        if not delivered.isdigit():
            raise InvalidInvoice(f"unexpected XRP amount on ledger: {delivered!r}")
        return Price(amount=delivered, asset="XRP")
    if isinstance(delivered, dict) and {"currency", "issuer", "value"} <= set(delivered):
        return Price(amount=str(delivered["value"]), asset=str(delivered["currency"]), issuer=str(delivered["issuer"]))
    raise InvalidInvoice(f"unexpected amount shape on ledger: {delivered!r}")


class InvoiceSigner:
    def __init__(self, secret: bytes, *, merchant_address: str, network: str) -> None:
        if not isinstance(secret, (bytes, bytearray)) or len(secret) < MIN_SECRET_BYTES:
            raise ValueError(f"invoice secret must be at least {MIN_SECRET_BYTES} bytes")
        self._secret = bytes(secret)
        self.merchant_address = merchant_address
        self.network = network

    @staticmethod
    def random_secret() -> bytes:
        return secrets.token_bytes(32)

    def _sign(self, route: str, price: Price, nonce: str, expires_at: int) -> str:
        message = "|".join([
            "flask-x402-xrpl/invoice", INVOICE_VERSION, route, price.canonical(),
            self.merchant_address, self.network, nonce, str(expires_at),
        ])
        digest = hmac.new(self._secret, message.encode("utf-8"), hashlib.sha256).hexdigest()
        return digest[:SIGNATURE_HEX_CHARS].upper()

    def issue(self, route: str, price: Price, ttl_seconds: int, *, now: float | None = None) -> str:
        if INVOICE_ID_SEPARATOR in route:
            raise ValueError(f"route may not contain {INVOICE_ID_SEPARATOR!r}")
        nonce = secrets.token_hex(NONCE_HEX_CHARS // 2).upper()
        expires_at = int(now if now is not None else time.time()) + int(ttl_seconds)
        sig = self._sign(route, price, nonce, expires_at)
        return f"{route}{INVOICE_ID_SEPARATOR}{INVOICE_VERSION}.{nonce}.{expires_at}.{sig}"

    @staticmethod
    def parse(invoice_id: str) -> ParsedInvoice:
        if not isinstance(invoice_id, str) or INVOICE_ID_SEPARATOR not in invoice_id:
            raise InvalidInvoice("not an invoice id")
        route, rest = invoice_id.rsplit(INVOICE_ID_SEPARATOR, 1)
        parts = rest.split(".")
        if len(parts) != 4 or parts[0] != INVOICE_VERSION:
            raise InvalidInvoice("unknown invoice format")
        _, nonce, expires, sig = parts
        if len(nonce) != NONCE_HEX_CHARS or len(sig) != SIGNATURE_HEX_CHARS or not expires.isdigit():
            raise InvalidInvoice("malformed invoice id")
        return ParsedInvoice(route=route, nonce=nonce, expires_at=int(expires), signature=sig, raw=invoice_id)

    def verify(self, invoice_id: str, price: Price, *, route: str | None = None,
               check_expiry: bool = True, now: float | None = None) -> ParsedInvoice:
        """Raises InvalidInvoice unless this server signed exactly this
        invoice, for this price (and this route, when one is given)."""
        inv = self.parse(invoice_id)
        if route is not None and inv.route != route:
            raise InvalidInvoice("invoice is for a different route")
        expected = self._sign(inv.route, price, inv.nonce, inv.expires_at)
        if not hmac.compare_digest(expected, inv.signature.upper()):
            raise InvalidInvoice("invoice signature does not match")
        if check_expiry and (now if now is not None else time.time()) > inv.expires_at:
            raise InvalidInvoice("invoice expired")
        return inv


def route_from_invoice_id(invoice_id: str) -> str | None:
    if not isinstance(invoice_id, str) or INVOICE_ID_SEPARATOR not in invoice_id:
        return None
    return invoice_id.rsplit(INVOICE_ID_SEPARATOR, 1)[0]
