"""Everything that asks the XRP Ledger a question. The ledger is the single
source of truth for "was this paid", "was this payment already used" and
"who paid it".

Why the server submits the payment itself: we tested the facilitator and
it will happily report success again for a payment that is ALREADY on the
ledger (anyone can copy a settled payment off the public chain). The
ledger, on the other hand, refuses the same signed payment twice - the
second submit comes back tefPAST_SEQ. So the server hands the signed
payment to the ledger itself, and only the request whose submit the
ledger accepted gets the answer. First one wins, and the ledger decides.
"""
from __future__ import annotations

import datetime
import hashlib
import time
from dataclasses import dataclass

from xrpl.clients import JsonRpcClient
from xrpl.models.requests import SubmitOnly, Tx
from xrpl.models.transactions import Transaction

from .invoices import InvalidInvoice, InvoiceSigner, ParsedInvoice, Price, price_from_ledger_amount

RIPPLE_EPOCH_OFFSET = 946684800
# The ledger took this signed payment: it is now in flight
ACCEPTED_SUBMIT_RESULTS = {"tesSUCCESS", "terQUEUED"}
# The ledger has seen this exact signed payment before
ALREADY_USED_RESULTS = {"tefPAST_SEQ", "tefALREADY"}


class LedgerError(RuntimeError):
    """The ledger could not be reached or gave an unusable answer."""


@dataclass(frozen=True)
class VerifiedPayment:
    transaction: str
    payer: str
    signing_public_key: str
    invoice: ParsedInvoice
    price: Price
    closed_at: datetime.datetime | None


def tx_hash_of_blob(signed_tx_blob: str) -> str:
    return Transaction.from_blob(signed_tx_blob).get_hash()


def submit_blob(client: JsonRpcClient, signed_tx_blob: str) -> str:
    """Returns the ledger's engine_result for this submit."""
    try:
        result = client.request(SubmitOnly(tx_blob=signed_tx_blob)).result
    except Exception as e:  # network, timeouts, bad JSON
        raise LedgerError(f"submit failed: {e}") from e
    engine = result.get("engine_result")
    if not isinstance(engine, str):
        raise LedgerError(f"submit gave no engine_result: {result.get('error') or result}")
    return engine


def fetch_tx(client: JsonRpcClient, tx_hash: str) -> dict | None:
    """The transaction as the ledger has it, or None if it doesn't know it."""
    try:
        resp = client.request(Tx(transaction=tx_hash))
    except Exception as e:
        raise LedgerError(f"tx lookup failed: {e}") from e
    result = resp.result
    if result.get("error") == "txnNotFound":
        return None
    if result.get("error"):
        raise LedgerError(f"tx lookup error: {result.get('error')}")
    return result


def wait_until_validated(client: JsonRpcClient, tx_hash: str, *, timeout_seconds: float,
                         poll_seconds: float = 1.0, sleep=time.sleep) -> dict | None:
    """Poll until the transaction is in a validated ledger. Returns it, or
    None on timeout (it may still land later - a receipt recovers that)."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        tx = fetch_tx(client, tx_hash)
        if tx is not None and tx.get("validated"):
            return tx
        if time.monotonic() >= deadline:
            return None
        sleep(poll_seconds)


def _tx_json(tx: dict) -> dict:
    # API v2 nests the fields under tx_json, API v1 puts them at the top level
    return tx.get("tx_json") or tx


def _memo_strings(tx_json: dict) -> list[str]:
    out = []
    for m in tx_json.get("Memos") or []:
        data = (m.get("Memo") or {}).get("MemoData")
        if not data:
            continue
        try:
            out.append(bytes.fromhex(data).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
    return out


def _closed_at(tx: dict) -> datetime.datetime | None:
    iso = tx.get("close_time_iso")
    if isinstance(iso, str):
        try:
            return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError:
            pass
    date = tx.get("date", _tx_json(tx).get("date"))
    if isinstance(date, int):
        return datetime.datetime.fromtimestamp(date + RIPPLE_EPOCH_OFFSET, tz=datetime.timezone.utc)
    return None


def verify_ledger_payment(tx: dict, signer: InvoiceSigner, *, route: str | None,
                          expected_invoice_id: str | None = None) -> VerifiedPayment:
    """Check a validated transaction, straight off the ledger, really is a
    payment this server asked for. Raises InvalidInvoice with the reason.

    Every check reads the ledger's own record, never what the client sent:
      - validated, and it succeeded (tesSUCCESS)
      - a Payment, to our merchant wallet
      - it carries an invoice id this server signed, for this route, at
        exactly the amount the ledger says was DELIVERED (so a partial
        payment or a cheaper payment can't pass)
    """
    if not tx.get("validated"):
        raise InvalidInvoice("payment is not validated yet")
    meta = tx.get("meta") or tx.get("metaData") or {}
    if meta.get("TransactionResult") != "tesSUCCESS":
        raise InvalidInvoice(f"payment failed on ledger: {meta.get('TransactionResult')}")
    tj = _tx_json(tx)
    if tj.get("TransactionType") != "Payment":
        raise InvalidInvoice("not a Payment")
    if tj.get("Destination") != signer.merchant_address:
        raise InvalidInvoice("payment went to a different wallet")
    delivered = meta.get("delivered_amount")
    if delivered in (None, "unavailable"):
        raise InvalidInvoice("ledger did not report a delivered amount")
    price = price_from_ledger_amount(delivered)

    candidates = _memo_strings(tj)
    if expected_invoice_id is not None:
        if expected_invoice_id not in candidates:
            raise InvalidInvoice("payment does not carry this invoice id")
        candidates = [expected_invoice_id]

    last_error = InvalidInvoice("payment carries no invoice id from this server")
    for memo in candidates:
        try:
            inv = signer.verify(memo, price, route=route, check_expiry=False)
        except InvalidInvoice as e:
            last_error = e
            continue
        invoice_field = tj.get("InvoiceID")
        if invoice_field and invoice_field.upper() != hashlib.sha256(memo.encode("utf-8")).hexdigest().upper():
            last_error = InvalidInvoice("InvoiceID field does not match the memo")
            continue
        return VerifiedPayment(
            transaction=tx.get("hash") or tj.get("hash") or "",
            payer=tj.get("Account", ""),
            signing_public_key=tj.get("SigningPubKey", ""),
            invoice=inv,
            price=price,
            closed_at=_closed_at(tx),
        )
    raise last_error
