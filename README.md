# flask-x402-xrpl

Charge AI agents per-request in XRP or RLUSD, right from a Flask route —
powered by [x402](https://github.com/x402-foundation/x402) on the
[XRP Ledger](https://xrpl.org).

```python
from flask import Flask
from flask_x402_xrpl import XRPLPaywall, TESTNET

app = Flask(__name__)
paywall = XRPLPaywall(merchant_address="rYourXRPLAddress...", **TESTNET)
# also set X402_INVOICE_SECRET in your environment (see "Your invoice secret" below)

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

x402 already has an official Python package from the x402 Foundation with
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

@paywall.require(amount="0.01", asset=RLUSD, issuer="rpcFL7MzZvGYFCihoUx9nrhhgAp4nSDdvG")  # testnet issuer
```

## Your invoice secret

Every 402 hands out an invoice id signed with a secret only your server
knows. Generate one once and keep it like a password:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
# put the output in your environment as X402_INVOICE_SECRET
```

Every server that shares the secret accepts the same invoices, and nothing
is lost on a restart. Without it, a random secret is used for that process
only (a warning tells you so): fine for a quick test, not for real use.

## How payments are protected

The server stores nothing. The XRP Ledger is the record of everything.

1. **No payment yet:** the route answers 402 with a price and a signed
   invoice id: `route::v1.nonce.expiry.signature`. The signature covers the
   route, the exact price, the currency, the issuer, your wallet and the
   network. Change any of it and it no longer matches.
2. **A payment arrives:** the server re-checks that signature for *this*
   route at *this* price (an invoice from a cheap route can't unlock a
   pricey one), and the facilitator checks the signed payment pays exactly
   that.
3. **The server submits the payment to the ledger itself.** The ledger
   accepts a given signed payment only once, so only the first request
   wins. Copying a payment off the public ledger and sending it again gets
   `409 this payment was already used`.
4. **The answer is served only after the payment is validated** and
   re-checked from the ledger's own record: it succeeded, it went to your
   wallet, and the amount *delivered* matches the signed price.

## If the connection drops after paying

The buyer paid, but never got the answer. Sending the same payment again
is refused (step 3), so instead the buyer sends a receipt: the transaction
hash, signed with the same wallet key that made the payment. The server
looks the payment up on the ledger and serves the answer again.

```python
from flask_x402_xrpl import make_receipt_header
from flask_x402_xrpl.receipts import find_my_payment

tx = find_my_payment(rpc_url, payer_address=wallet.classic_address,
                     merchant_address="rMerchant...", path="/api/joke")
header = make_receipt_header(wallet, path="/api/joke", merchant_address="rMerchant...",
                             network="xrpl:1", transaction=tx)
requests.get("https://yoursite.com/api/joke", headers={"PAYMENT-RECEIPT": header})
```

Transactions are public, so the hash alone proves nothing. The signature
proves the request comes from whoever holds the paying wallet's private
key. It names the route, your wallet, the network and the time, so it can't
be moved to another route or site, and it goes stale after 5 minutes.
The buyer signs a fresh one whenever they need it. Nothing about the
receipt is stored anywhere: the payment on the ledger is the record.

How long a receipt keeps working is set per route, because a receipt
unlocks the route, not one saved response:

```python
from flask_x402_xrpl import FOREVER

@paywall.require(xrp="0.000001")                                # pay-per-call API: 5 minutes, enough to recover a dropped answer
@paywall.require(xrp="0.5", receipt_ttl_seconds=FOREVER)        # bought once, kept: a newsletter issue, a report
@paywall.require(xrp="0.000001", receipt_ttl_seconds=0)         # strict: one payment, one answer, no receipts
```

Change the default for every route with `XRPLPaywall(..., receipt_ttl_seconds=...)`.
"Forever" needs two things to stay true: keep the same `X402_INVOICE_SECRET`
(a new secret means old invoices no longer check out), and use an `rpc_url`
whose node keeps the full ledger history (many public nodes only keep
recent ledgers).

What this does not do: stop a buyer from sharing the answer once they have
it. It stops anyone getting it *from your server* without paying. Use HTTPS
in production so nobody on the network can read the answers or receipts.

For strict first-come-first-served, point `rpc_url` at one node you trust
(all your servers using the same one), rather than a load-balanced pool.

## The bundled dashboard

```python
from flask_x402_xrpl.dashboard import register_dashboard
register_dashboard(app, paywall)   # -> /paywall/admin
```

Shows your current wallet balance, total revenue by asset, and every
settlement with its route and transaction hash — **all read straight from
the XRP Ledger itself**, not a database this library maintains. The route
each payment was for is recovered by decoding the transaction's own
on-chain memo, and a row only counts if that memo is an invoice your server
signed for the exact amount the ledger says was delivered. Payments that
failed on the ledger, or that someone sent with a made-up memo, don't count
as sales. Restart your server, redeploy, lose your disk — the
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
holds anyone's private keys. Your Flask app signs no payments: the buyer
signs, a third-party facilitator ([T54](https://xrpl-x402.t54.ai/)) checks
the payment matches the price, and your app hands the already-signed payment
to the ledger and reads the result back. You're responsible for your own merchant wallet's key handling, same
as any other software that talks to your wallet.

## Status

Early (`0.2.0`). Tested with an offline suite (fake ledger and facilitator,
every attack above plus races, restarts and multiple servers) and a live
testnet suite that makes real payments in XRP and RLUSD, including through
the official x402 buyer library:

```bash
uv run pytest -q                                          # offline, ~6 seconds
X402_LIVE_TESTS=1 uv run pytest -q tests/test_live_testnet.py   # live testnet, ~70 seconds
```

**Upgrading from 0.1.0:** `invoice_store=` is gone (nothing is stored now)
and invoice ids have a new signed format, so payments made with 0.1.0 no
longer show on the dashboard. `xrp=` now refuses amounts that aren't a whole
number of drops instead of silently rounding down. Issues and PRs welcome.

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
