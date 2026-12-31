"""Receipts: get the answer again for a payment already on the ledger.

The problem: a buyer pays, the payment settles, and the connection drops
before the answer arrives. They paid and got nothing, and sending the same
payment again is refused (the ledger won't take it twice).

The fix: the payment on the ledger IS the receipt. The buyer sends

    PAYMENT-RECEIPT: base64(JSON {v, transaction, publicKey, timestamp, signature})

and the server looks the transaction up on the ledger itself.

Why a stranger can't use someone else's receipt: every transaction on the
ledger is public, so the hash alone proves nothing. The buyer must also
sign a short message with the SAME key that signed the payment. Only the
buyer holds that private key. The message names the exact route, the
merchant, the network, the transaction and the current time, so a
signature can't be moved to another route or another site, and it goes
stale after a few minutes.
"""
from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass

from xrpl.core import keypairs

RECEIPT_HEADER = "PAYMENT-RECEIPT"
RECEIPT_VERSION = 1
DEFAULT_CLOCK_SKEW_SECONDS = 300
_HASH_RE = re.compile(r"^[0-9A-Fa-f]{64}$")
_PUBKEY_RE = re.compile(r"^[0-9A-Fa-f]{66}$")


class InvalidReceipt(ValueError):
    pass


@dataclass(frozen=True)
class Receipt:
    transaction: str
    public_key: str
    timestamp: int
    signature: str


def receipt_message(*, method: str, path: str, merchant_address: str, network: str,
                    transaction: str, timestamp: int) -> bytes:
    return "|".join([
        "flask-x402-xrpl/receipt", f"v{RECEIPT_VERSION}", method.upper(), path,
        merchant_address, network, transaction.upper(), str(int(timestamp)),
    ]).encode("utf-8")


def make_receipt_header(wallet, *, path: str, merchant_address: str, network: str,
                        transaction: str, method: str = "GET", timestamp: int | None = None) -> str:
    """Buyer side. `wallet` is the xrpl.wallet.Wallet that made the payment."""
    ts = int(timestamp if timestamp is not None else time.time())
    msg = receipt_message(method=method, path=path, merchant_address=merchant_address,
                          network=network, transaction=transaction, timestamp=ts)
    sig = keypairs.sign(msg, wallet.private_key)
    body = {"v": RECEIPT_VERSION, "transaction": transaction.upper(), "publicKey": wallet.public_key,
            "timestamp": ts, "signature": sig}
    return base64.b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).decode()


def parse_receipt(header_value: str) -> Receipt:
    try:
        body = json.loads(base64.b64decode(header_value, validate=True))
    except Exception as e:
        raise InvalidReceipt(f"receipt is not valid base64 JSON: {e}") from e
    if not isinstance(body, dict) or body.get("v") != RECEIPT_VERSION:
        raise InvalidReceipt("unknown receipt version")
    tx, pk, ts, sig = body.get("transaction"), body.get("publicKey"), body.get("timestamp"), body.get("signature")
    if not isinstance(tx, str) or not _HASH_RE.match(tx):
        raise InvalidReceipt("receipt transaction must be a 64-hex hash")
    if not isinstance(pk, str) or not _PUBKEY_RE.match(pk):
        raise InvalidReceipt("receipt publicKey must be a 33-byte hex key")
    if type(ts) is not int:
        raise InvalidReceipt("receipt timestamp must be an integer")
    if not isinstance(sig, str) or not re.fullmatch(r"[0-9A-Fa-f]{16,200}", sig):
        raise InvalidReceipt("receipt signature must be hex")
    return Receipt(transaction=tx.upper(), public_key=pk.upper(), timestamp=ts, signature=sig.upper())


def check_receipt_signature(receipt: Receipt, *, method: str, path: str, merchant_address: str,
                            network: str, now: float | None = None,
                            clock_skew_seconds: int = DEFAULT_CLOCK_SKEW_SECONDS) -> None:
    now_s = now if now is not None else time.time()
    if abs(now_s - receipt.timestamp) > clock_skew_seconds:
        raise InvalidReceipt("receipt timestamp is too old or in the future - sign a fresh one")
    msg = receipt_message(method=method, path=path, merchant_address=merchant_address, network=network,
                          transaction=receipt.transaction, timestamp=receipt.timestamp)
    try:
        ok = keypairs.is_valid_message(msg, bytes.fromhex(receipt.signature), receipt.public_key)
    except Exception:
        ok = False
    if not ok:
        raise InvalidReceipt("receipt signature is not valid for this key")


def find_my_payment(rpc_url: str, *, payer_address: str, merchant_address: str, path: str,
                    limit: int = 50) -> str | None:
    """Buyer side helper for when the connection dropped and you don't know
    the transaction hash: the newest successful payment from you to this
    merchant for this route, read from the ledger. None if there isn't one."""
    from xrpl.clients import JsonRpcClient
    from xrpl.models.requests import AccountTx
    from .invoices import route_from_invoice_id

    result = JsonRpcClient(rpc_url).request(
        AccountTx(account=payer_address, ledger_index_min=-1, ledger_index_max=-1, limit=limit)
    ).result
    for entry in result.get("transactions", []):
        if not entry.get("validated"):
            continue
        tj = entry.get("tx_json") or entry.get("tx") or {}
        meta = entry.get("meta") or {}
        if tj.get("TransactionType") != "Payment" or tj.get("Account") != payer_address:
            continue
        if tj.get("Destination") != merchant_address or meta.get("TransactionResult") != "tesSUCCESS":
            continue
        for m in tj.get("Memos") or []:
            data = (m.get("Memo") or {}).get("MemoData")
            try:
                memo = bytes.fromhex(data).decode("utf-8") if data else ""
            except (ValueError, UnicodeDecodeError):
                continue
            if route_from_invoice_id(memo) == path:
                return entry.get("hash") or tj.get("hash")
    return None
