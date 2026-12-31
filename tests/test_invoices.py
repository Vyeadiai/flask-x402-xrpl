import time

import pytest

from flask_x402_xrpl.invoices import InvalidInvoice, InvoiceSigner, Price, canonical_decimal, route_from_invoice_id

M = "rMerchantXXXXXXXXXXXXXXXXXXXXXXXXX"
S = InvoiceSigner(b"k" * 32, merchant_address=M, network="xrpl:1")
P = Price(amount="10", asset="XRP")


def test_roundtrip_and_shape():
    inv = S.issue("/api/joke", P, 900)
    assert inv.startswith("/api/joke::v1.")
    parsed = S.verify(inv, P, route="/api/joke")
    assert parsed.route == "/api/joke"
    assert route_from_invoice_id(inv) == "/api/joke"


def test_every_invoice_is_unique():
    ids = {S.issue("/a", P, 900) for _ in range(5000)}
    assert len(ids) == 5000


@pytest.mark.parametrize("mutate", [
    lambda i: i.replace("/api/joke::", "/api/other::"),          # route
    lambda i: i[:-1] + ("0" if i[-1] != "0" else "1"),            # signature
    lambda i: _bump_nonce(i),                                    # nonce
    lambda i: _bump_expiry(i),                                   # expiry pushed later
    lambda i: i.replace("::v1.", "::v2."),                       # version
    lambda i: i + "0",                                           # length
    lambda i: "",
    lambda i: "no-separator",
    lambda i: "/api/joke::v1.only.three",
])
def test_any_tampering_is_refused(mutate):
    inv = S.issue("/api/joke", P, 900)
    with pytest.raises(InvalidInvoice):
        S.verify(mutate(inv), P)


def _bump_nonce(inv):
    route, rest = inv.split("::")
    v, nonce, exp, sig = rest.split(".")
    nonce = ("0" if nonce[0] != "0" else "1") + nonce[1:]
    return f"{route}::{v}.{nonce}.{exp}.{sig}"


def _bump_expiry(inv):
    route, rest = inv.split("::")
    v, nonce, exp, sig = rest.split(".")
    return f"{route}::{v}.{nonce}.{int(exp) + 100000}.{sig}"


@pytest.mark.parametrize("other", [
    Price(amount="1", asset="XRP"),
    Price(amount="11", asset="XRP"),
    Price(amount="10", asset="USD", issuer="rIssuer"),
])
def test_signature_covers_the_price(other):
    inv = S.issue("/r", P, 900)
    with pytest.raises(InvalidInvoice):
        S.verify(inv, other)


def test_signature_covers_issuer_and_currency():
    p = Price(amount="0.5", asset="524C555344000000000000000000000000000000", issuer="rA")
    inv = S.issue("/r", p, 900)
    S.verify(inv, p)
    with pytest.raises(InvalidInvoice):
        S.verify(inv, Price(amount="0.5", asset=p.asset, issuer="rB"))
    with pytest.raises(InvalidInvoice):
        S.verify(inv, Price(amount="0.5", asset="USD", issuer="rA"))


@pytest.mark.parametrize("signer", [
    InvoiceSigner(b"x" * 32, merchant_address=M, network="xrpl:1"),       # other secret
    InvoiceSigner(b"k" * 32, merchant_address="rOther", network="xrpl:1"),  # other merchant
    InvoiceSigner(b"k" * 32, merchant_address=M, network="xrpl:0"),       # other network
])
def test_other_server_or_network_cannot_accept_it(signer):
    inv = S.issue("/r", P, 900)
    with pytest.raises(InvalidInvoice):
        signer.verify(inv, P)


def test_route_check():
    inv = S.issue("/cheap", P, 900)
    with pytest.raises(InvalidInvoice, match="different route"):
        S.verify(inv, P, route="/pricey")


def test_expiry():
    now = time.time()
    inv = S.issue("/r", P, 60, now=now)
    S.verify(inv, P, now=now + 59)
    with pytest.raises(InvalidInvoice, match="expired"):
        S.verify(inv, P, now=now + 61)
    S.verify(inv, P, now=now + 10**6, check_expiry=False)  # receipts/dashboard: history doesn't expire


def test_same_secret_new_process_still_accepts():
    inv = S.issue("/r", P, 900)
    restarted = InvoiceSigner(b"k" * 32, merchant_address=M, network="xrpl:1")
    restarted.verify(inv, P)


@pytest.mark.parametrize("a,b", [("0.00001", "1e-5"), ("0.00001", "0.000010"), ("1000", "1E+3"), ("1", "1.000")])
def test_one_spelling_per_amount(a, b):
    assert canonical_decimal(a) == canonical_decimal(b)
    pa = Price(amount=a, asset="USD", issuer="rA")
    pb = Price(amount=b, asset="USD", issuer="rA")
    inv = S.issue("/r", pa, 900)
    S.verify(inv, pb)


def test_bad_inputs():
    with pytest.raises(ValueError):
        InvoiceSigner(b"short", merchant_address=M, network="xrpl:1")
    with pytest.raises(ValueError):
        S.issue("/a::b", P, 900)
    with pytest.raises(InvalidInvoice):
        canonical_decimal("NaN")
    with pytest.raises(InvalidInvoice):
        Price(amount="1", asset="RLUSD", issuer="rA").canonical()
