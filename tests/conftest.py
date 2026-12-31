"""Offline fakes: a fake ledger and a fake facilitator that behave like the
real ones on the points that matter (we measured the real ones on testnet:
the ledger refuses the same signed payment twice with tefPAST_SEQ; the
facilitator rejects a payment whose amount/destination doesn't match).
No network, no money - these run in a second, as often as we like."""
from __future__ import annotations

import base64
import datetime
import hashlib
import itertools
import json
import threading

import pytest
from flask import Flask
from xrpl.core.binarycodec import decode
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import SubmitOnly, Tx
from xrpl.models.transactions import Memo, Payment, Transaction
from xrpl.transaction import sign
from xrpl.wallet import Wallet
from x402_xrpl.client.presigned_payment_payer import build_payment_header_for_signed_blob
from x402_xrpl.types import PaymentRequirements, PaymentVerifyResponse

from flask_x402_xrpl import XRPLPaywall

SECRET = bytes(range(32))
RLUSD = "524C555344000000000000000000000000000000"
ISSUER = Wallet.create().classic_address
_seq = itertools.count(100)


class FakeResponse:
    def __init__(self, result):
        self.result = result


class FakeLedger:
    """Mimics rippled: first submit of a signed blob wins, later ones get
    tefPAST_SEQ. Validates instantly unless told otherwise."""

    def __init__(self):
        self.txs: dict[str, dict] = {}
        self.submits: list[str] = []
        self.lock = threading.Lock()
        self.final_result = "tesSUCCESS"
        self.submit_result = None  # force an engine result
        self.validate = True
        self.delivered_override = None
        self.down = False
        self.close_time = datetime.datetime.now(datetime.timezone.utc)

    def request(self, req):
        if self.down:
            raise ConnectionError("ledger down")
        if isinstance(req, SubmitOnly):
            with self.lock:
                self.submits.append(req.tx_blob)
                if self.submit_result:
                    return FakeResponse({"engine_result": self.submit_result})
                h = Transaction.from_blob(req.tx_blob).get_hash()
                if h in self.txs:
                    return FakeResponse({"engine_result": "tefPAST_SEQ"})
                self.add_blob(req.tx_blob)
                return FakeResponse({"engine_result": "tesSUCCESS"})
        if isinstance(req, Tx):
            tx = self.txs.get(req.transaction.upper())
            if tx is None:
                return FakeResponse({"error": "txnNotFound"})
            return FakeResponse(tx)
        raise AssertionError(f"unexpected request {req}")

    def add_blob(self, blob, *, result=None, delivered=None, validated=None, close_time=None):
        h = Transaction.from_blob(blob).get_hash()
        tj = decode(blob)
        self.txs[h] = {
            "hash": h,
            "validated": self.validate if validated is None else validated,
            "tx_json": tj,
            "meta": {"TransactionResult": result or self.final_result,
                     "delivered_amount": delivered or self.delivered_override or tj["Amount"]},
            "close_time_iso": (close_time or self.close_time).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return h


class FakeFacilitator:
    """Checks the signed payment against the requirements the SERVER passes,
    like the real T54 facilitator does (amount_mismatch / destination_mismatch)."""

    def __init__(self):
        self.calls = 0
        self.force = None  # None | "invalid" | "down"

    def verify(self, *, payment_header, payment_requirements):
        self.calls += 1
        if self.force == "down":
            raise ConnectionError("facilitator down")
        if self.force == "invalid":
            return PaymentVerifyResponse(is_valid=False, invalid_reason="forced_invalid")
        payload = json.loads(base64.b64decode(payment_header))
        tj = decode(payload["payload"]["signedTxBlob"])
        r = payment_requirements
        if tj["Destination"] != r.pay_to:
            return PaymentVerifyResponse(is_valid=False, invalid_reason="destination_mismatch")
        amt = tj["Amount"]
        if r.asset == "XRP":
            if amt != r.amount:
                return PaymentVerifyResponse(is_valid=False, invalid_reason="amount_mismatch")
        else:
            if not isinstance(amt, dict) or amt["value"] != r.amount or amt["currency"] != r.asset:
                return PaymentVerifyResponse(is_valid=False, invalid_reason="amount_mismatch")
        inv = r.extra["invoiceId"]
        memos = [bytes.fromhex(m["Memo"]["MemoData"]).decode() for m in tj.get("Memos", [])]
        if inv not in memos:
            return PaymentVerifyResponse(is_valid=False, invalid_reason="invoice_mismatch")
        if payload.get("accepted") != r.to_dict():
            return PaymentVerifyResponse(is_valid=False, invalid_reason="payment_requirements_mismatch")
        return PaymentVerifyResponse(is_valid=True, payer=tj["Account"])


def sign_payment(wallet: Wallet, req: PaymentRequirements, *, amount=None, destination=None,
                 invoice_id=None, memo=None, sequence=None) -> str:
    inv = invoice_id or req.invoice_id()
    if req.asset == "XRP":
        amt = amount or req.amount
    else:
        amt = IssuedCurrencyAmount(currency=req.asset, issuer=req.extra["issuer"], value=amount or req.amount)
    tx = Payment(
        account=wallet.classic_address,
        destination=destination or req.pay_to,
        amount=amt,
        memos=[Memo(memo_data=(memo or inv).encode().hex().upper())],
        invoice_id=hashlib.sha256(inv.encode()).hexdigest().upper(),
        source_tag=req.extra.get("sourceTag"),
        sequence=sequence or next(_seq),
        fee="12",
        last_ledger_sequence=10_000_000,
    )
    return sign(tx, wallet).blob()


def header_for(req: PaymentRequirements, blob: str, invoice_id=None) -> str:
    return build_payment_header_for_signed_blob(req=req, signed_tx_blob=blob, invoice_id=invoice_id or req.invoice_id())


class Shop:
    """A Flask app with 3 paid routes on a fake ledger + facilitator."""

    def __init__(self, secret=SECRET, merchant=None, ledger=None, facilitator=None, **kw):
        self.merchant = merchant or Wallet.create().classic_address
        self.ledger = ledger or FakeLedger()
        self.facilitator = facilitator or FakeFacilitator()
        self.served = {"cheap": 0, "pricey": 0, "rl": 0}
        self.pw = XRPLPaywall(merchant_address=self.merchant, network="xrpl:1",
                              facilitator_url="http://unused", invoice_secret=secret,
                              facilitator=self.facilitator, ledger_client=self.ledger, **kw)
        app = Flask(__name__)
        pw = self.pw

        @app.route("/cheap")
        @pw.require(xrp="0.000001")
        def cheap():
            self.served["cheap"] += 1
            return {"content": "cheap"}

        @app.route("/pricey")
        @pw.require(xrp="0.00001")
        def pricey():
            self.served["pricey"] += 1
            return {"content": "PRICEY SECRET"}

        @app.route("/rl")
        @pw.require(amount="0.00001", asset=RLUSD, issuer=ISSUER)
        def rl():
            self.served["rl"] += 1
            return {"content": "RLUSD SECRET"}

        self.app = app
        self.client = app.test_client()

    def challenge(self, path):
        r = self.client.get(path)
        assert r.status_code == 402, r.get_data(as_text=True)
        return PaymentRequirements.from_dict(r.get_json()["accepts"][0])

    def pay(self, path, header):
        return self.client.get(path, headers={"PAYMENT-SIGNATURE": header})


@pytest.fixture
def buyer():
    return Wallet.create()


@pytest.fixture
def shop():
    return Shop()
