# The desk

This file is what your AI reads first, every session. A desk that says last
month is worse than a desk that says nothing. This one runs long because Ed
asked for a full, detailed handoff (2026-11-24) - treat it as the complete
record of how we got here, not just a status line.

## What this project is

A pip-installable Flask extension: `@paywall.require(xrp="0.001")` on any
route makes an AI agent pay per-request in XRP via the x402 protocol on the
XRP Ledger, settled for real, verified against a real hosted facilitator
(T54). Bundled with it: an earnings dashboard that reads the real ledger
directly, not a database we maintain. Deliberately not a novel idea - Ed's
framing from the start: "shovels, not gold." Reuses proven patterns (Stripe
dashboard, Flask-Login-style extension) pointed at a new payment rail, in a
spot where nobody has Flask (WSGI) support yet - everything existing is
FastAPI/ASGI-only, confirmed by reading the actual installed packages, not
guessed.

## How we got here (chronological, the decisions that mattered)

1. **Protocol choice: x402, not MPP.** MPP had the more exciting feature
   (payment-channel session billing, near-free per-request metering) but
   verified-false-positive risk: no Flask support on ANY chain, and its best
   feature only works for XRP today - RLUSD/issued-currency channels need
   an amendment (XLS-93d) that wasn't even a formal proposal, just an
   unmerged GitHub PR. x402 has an official, Linux-Foundation-governed
   Python package with Flask support already (`x402[flask]`), just not
   wired to XRPL yet. Lower protocol risk, real gap to fill.
2. **Discovered by reading the actual installed source** (not docs, which
   didn't say this): the official generic Flask middleware exists and is
   sophisticated, but XRPL has no portable "scheme" plugged into it -
   `x402_xrpl`'s entire server-side logic lives inside a 1,010-line
   FastAPI-only file. The reusable part underneath is `FacilitatorClient`
   (sync, framework-agnostic, just 3 HTTP calls: `/supported` `/verify`
   `/settle`) - that's what we built on, not the FastAPI file.
3. **Facilitator URL confirmed from two independent sources** (not
   guessed): testnet `https://xrpl-facilitator-testnet.t54.ai`, mainnet
   `https://xrpl-facilitator-mainnet.t54.ai` (not touched). No API key
   needed for testnet.
4. **First real spike (`spike.py`) proved the 402 half only** - no
   verification yet, any payment header string got through. Deliberate
   small first step.
5. **Added real `facilitator.verify()`** - immediately hit two genuinely
   non-obvious requirements, found only by running real code against the
   real facilitator, not documented anywhere we'd read:
   - **Invoice binding is mandatory.** The payer library
     (`XRPLPresignedPaymentPayer`) refuses to sign without
     `PaymentRequirements.extra["invoiceId"]`. Server must generate one per
     challenge and recover it at verify-time by decoding the
     `PAYMENT-SIGNATURE` header (`base64 → json → PaymentPayload.from_dict`
     → `payload["invoiceId"]`).
   - **SourceTag default is required.** `x402_xrpl`'s own documented
     default is `extra["sourceTag"] = 804681468`. Their FastAPI helper
     auto-injects it; we build `PaymentRequirements` by hand, so we must
     set it ourselves or the facilitator rejects with `source_tag_mismatch`.
   - Also confirmed by running it: network id is `"xrpl:1"` for testnet
     (CAIP-2 style), not `"xrpl:testnet"`.
6. **Two funded testnet wallets created** via the public faucet:
   buyer (`BUYER_XRPL_SEED`/`BUYER_XRPL_ADDRESS`) and merchant
   (`MERCHANT_XRPL_SEED`/`MERCHANT_XRPL_ADDRESS`), both in `.env`
   (gitignored, never pasted into chat).
7. **Full verify → settle proven for real, multiple times.** Real signed
   XRP payments, real transaction hashes, independently verified on the
   actual ledger (not just trusted script output) via
   `xrpl.clients.JsonRpcClient` + a `Tx` request: `validated: True`, real
   `Payment` transaction, correct destination, `SourceTag` matching.
8. **Generalized into the real package.** `XRPLPaywall` class
   (Flask-Login-style: configure once, decorate any route) +
   `.require()` decorator in `src/flask_x402_xrpl/__init__.py`. `spike.py`
   rewritten to use it (10 lines, down from ~90 hand-rolled) and re-tested
   - new transaction hash, same success. The refactor is proven
   behavior-identical, not restructured on faith.
9. **Dashboard built, then corrected twice - both times on Ed's question,
   not mine, both times a real architecture fix:**
   - First version read an in-memory Python list → Ed asked "does this
     persist? are we checking the ledger?" It didn't, and we weren't.
     Rewrote to query `AccountTx` on the real ledger directly.
   - Ed then asked "how do you know a transaction settled via x402
     specifically?" - correct catch: `SourceTag` alone is just an integer
     anyone could reuse, spoofed or coincidental. Real fix found by reading
     the payer library's source: the on-chain `InvoiceID` field is
     literally `SHA-256(our invoice_id)` - cryptographic proof, not a
     convention.
   - Ed then asked the best question of the session: "shouldn't the
     blockchain just BE the source of truth?" Answer: yes, further than
     we'd gone. The route is now encoded INSIDE the invoice_id itself
     (`"{route}::{uuid}"`), which the payer library writes on-chain
     verbatim as the transaction's Memo (confirmed by decoding a real one:
     got back our literal invoice_id string). The dashboard decodes the
     route straight from the on-chain memo - **zero persistent database,
     nothing that can drift from what actually happened.** Round-trip
     proven offline before spending a real payment on it.
   - This simplified `storage.py` back down: `InMemoryInvoiceStore` now
     only needs to stop one invoice being redeemed twice inside its ~900s
     window - not a historical record anymore (the chain is), so losing it
     on a restart is a low-stakes edge case, not lost data.
10. **Pricing API made hard-to-misread.** Ed caught that
    `amount="1000", asset="XRP"` reads like 1000 XRP but is actually 1000
    drops (0.001 XRP) - a real, dangerous ambiguity for a payments library.
    Fixed: `.require(xrp="0.001")` is the recommended path (exact
    `Decimal`-based conversion to drops, no float drift, verified).
    `amount=`/`asset=` still exists for raw native units (needed for IOUs,
    which are NOT in drops). Passing both or neither raises a clear error.
11. **Dashboard UI polish**: dark mode by default (Matrix-adjacent but
    separate product, not the RAG tool's theme), then a light/dark toggle
    (persisted via `localStorage`, wrapped in try/catch), a drops/XRP unit
    toggle (defaults to XRP), and a circular auto-refresh countdown button
    (fills clockwise over 60s via `conic-gradient`, full circle = reload;
    manual click works but is locked for the first ~7s after any load so it
    can't be hammered).

## Honest, known gaps - not yet done

- **RLUSD / issued-currency (IOU) support is NOT wired.** Confirmed from
  `x402_xrpl`'s own README: IOUs need `extra["issuer"]` and use a decimal
  `amount` (not drops) - our `_issue_requirements()` doesn't set `issuer`
  yet. Passing a non-XRP `asset=` today would silently build a broken
  request. XRP only, for now.
- **No automated tests at all.** Everything has been proven by hand, live,
  against the real testnet facilitator - real confidence, but no
  regression safety net.
- **No LICENSE file, no README content** (`README.md` is currently empty -
  checked, not assumed), `pyproject.toml`'s `description` field is still
  the `uv init` placeholder ("Add your description here"), no author info.
- **Zero git commits.** Checked directly: `git log` reports "does not have
  any commits yet." Everything this entire session exists only as
  uncommitted files on disk. No remote configured either.
- **No CI, no GitHub Actions workflow** (needed for PyPI Trusted
  Publishing, the secure publish method we researched - requires a real
  GitHub repo with a workflow file, not just local git).
- **PyPI package name availability**: confirmed free via PyPI's JSON API
  (not the HTML page, which hit a bot-challenge) - `flask-x402-xrpl` is
  unclaimed, no conflict.
- Cross-currency payments (buyer pays in a different asset than quoted,
  opt-in on the merchant side) - not needed yet, documented as existing in
  `x402_xrpl` but not built into our decorator.

## Next - the real path to "deploying" this (it's a library: deploying = publishing to PyPI)

1. ~~Confirm the PyPI name is actually free~~ - done, `flask-x402-xrpl` confirmed unclaimed.
2. Write a real `pyproject.toml` description, author, license classifier;
   write a real `README.md` (what it does, the `xrp=` example, the
   dashboard, the "ledger is the source of truth" pitch); add a LICENSE
   file (MIT/Apache 2.0 - standard "AS IS" disclaimer, discussed earlier
   as the real liability-reduction step for a self-hosted, non-custodial
   library).
3. Commit everything to git for the first time, create a GitHub repo, push.
4. Set up PyPI Trusted Publishing (OIDC via GitHub Actions - no stored
   token) rather than a plain API token, given this is payment-adjacent
   code and PyPI has real, confirmed 2026 malware activity around
   wallet/crypto packages specifically.
5. Enable 2FA on the PyPI account (hardware key recommended) - mandatory
   to publish at all, not optional.
6. `uv build` + first `uv publish`.
7. Open question for Ed: tackle RLUSD/IOU support before publishing v1, or
   ship XRP-only first and add it after.
