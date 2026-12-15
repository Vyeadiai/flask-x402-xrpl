# flask-x402-xrpl

Charge AI agents per-request in XRP or RLUSD, right from a Flask route —
powered by [x402](https://github.com/x402-foundation/x402) on the
[XRP Ledger](https://xrpl.org).

```python
from flask import Flask
from flask_x402_xrpl import XRPLPaywall, TESTNET

app = Flask(__name__)
paywall = XRPLPaywall(merchant_address="rYourXRPLAddress...", **TESTNET)

@app.route("/api/joke")
@paywall.require(xrp="0.001")
def joke():
    return {"joke": "Why do programmers prefer dark mode? Because light attracts bugs."}
```

No account for the agent to sign up for, no credit card, no checkout flow —
an agent that hits this route without paying gets an HTTP 402 with a price
quote; one that pays gets served immediately, settled for real on the XRP
Ledger.

## Why this exists

x402 already has an official, Linux-Foundation-governed Python package with
Flask support (`x402[flask]`) — but not for XRPL. The XRPL-specific package
(`x402_xrpl`) only ships FastAPI integration. This fills that gap: a thin,
honest Flask extension built on both, not a reimplementation of either.

## Install

```bash
pip install flask-x402-xrpl
# or
uv add flask-x402-xrpl
```

## Pricing a route

```python
@paywall.require(xrp="0.001")   # recommended: human XRP, converted to exact drops for you
```

`amount="1000"` (raw drops) also works, but is easy to misread as 1000 XRP
when it's actually 0.001 XRP — `xrp=` exists specifically so that mistake
isn't possible.

For RLUSD or any other issued currency, pass the currency code and issuer
together — XRPL identifies an issued currency by both:

```python
RLUSD = "524C555344000000000000000000000000000000"  # "RLUSD", hex (5 chars needs 40-hex, not literal text)

@paywall.require(amount="0.01", asset=RLUSD, issuer="rQhWct2fv4Vc4KRjRgMrxa8xPN9Zx9iLKV")  # testnet issuer
```

## The bundled dashboard

```python
from flask_x402_xrpl.dashboard import register_dashboard
register_dashboard(app, paywall)   # -> /paywall/admin
```

Shows your current wallet balance, total revenue by asset, and every
settlement with its route and transaction hash — **all read straight from
the XRP Ledger itself**, not a database this library maintains. The route
each payment was for is recovered by decoding the transaction's own
on-chain memo. Restart your server, redeploy, lose your disk — the
dashboard's data doesn't move, because it was never actually stored
anywhere by this library in the first place.

## Testnet vs. mainnet

```python
from flask_x402_xrpl import TESTNET, MAINNET

XRPLPaywall(merchant_address="...", **TESTNET)  # XRP Ledger testnet, fake money, for development
XRPLPaywall(merchant_address="...", **MAINNET)  # real XRPL, real money
```

Get a funded testnet wallet free from the
[XRPL testnet faucet](https://xrpl.org/resources/dev-tools/xrp-faucets) to
develop against `TESTNET` before ever touching `MAINNET`.

## What this is not

Not a payment processor, not custodial, not a hosted service — it never
holds anyone's private keys. Your Flask app signs nothing; it only verifies
and settles payments through a third-party facilitator
([T54](https://xrpl-x402.t54.ai/)) that does the XRPL-specific verification
work. You're responsible for your own merchant wallet's key handling, same
as any other software that talks to your wallet.

## Status

Early (`0.1.0`) — the core payment flow (challenge → verify → settle →
deliver) is proven end-to-end on testnet for both XRP and RLUSD, each
independently verified on the real ledger, not just trusted from script
output. No automated test suite yet. Issues and PRs welcome.

## License

MIT — see [LICENSE](LICENSE).

---

Built in a single extended pair-programming session with
[Claude Code](https://claude.com/claude-code) — every design decision and
bug fix along the way (the invoice-binding requirement, the SourceTag
default, encoding the route into the on-chain memo to make the ledger a
genuine source of truth) came from actually running real code against a
real testnet facilitator, not from documentation that didn't cover any of
it.
