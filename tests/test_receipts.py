"""The disconnect case and every way a stranger might try to use someone
else's payment."""
import base64
import datetime
import json
import time

import pytest
from xrpl.constants import CryptoAlgorithm
from xrpl.wallet import Wallet

from flask_x402_xrpl import make_receipt_header
from flask_x402_xrpl.dashboard import fetch_ledger_settlements
from conftest import Shop, FakeLedger, header_for, sign_payment


def paid(shop, buyer, path="/pricey"):
    """Pay, but pretend the connection dropped: we keep only the tx hash."""
    req = shop.challenge(path)
    blob = sign_payment(buyer, req)
    r = shop.pay(path, header_for(req, blob))
    assert r.status_code == 200
    shop.served = {k: 0 for k in shop.served}  # forget we ever saw the answer
    return json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))["transaction"], header_for(req, blob)


def redeem(shop, wallet, tx, path="/pricey", **kw):
    h = make_receipt_header(wallet, path=kw.pop("sign_path", path), merchant_address=kw.pop("merchant", shop.merchant),
                            network=kw.pop("network", "xrpl:1"), transaction=tx, **kw)
    return shop.client.get(path, headers={"PAYMENT-RECEIPT": h})


def test_buyer_gets_the_answer_again_after_a_dropped_connection(shop, buyer):
    tx, header = paid(shop, buyer)
    assert shop.pay("/pricey", header).status_code == 409  # resending the payment is refused...
    r = redeem(shop, buyer, tx)                             # ...but the receipt works
    assert r.status_code == 200 and r.get_json() == {"content": "PRICEY SECRET"}
    assert redeem(shop, buyer, tx).status_code == 200      # and again, inside the window
    assert shop.served["pricey"] == 2


def test_works_after_a_restart_or_on_another_server(buyer):
    ledger = FakeLedger()
    a = Shop(ledger=ledger)
    tx, _ = paid(a, buyer)
    b = Shop(ledger=ledger, merchant=a.merchant)
    assert redeem(b, buyer, tx).status_code == 200


def test_ed25519_wallets_work_too(shop):
    w = Wallet.create(algorithm=CryptoAlgorithm.ED25519)
    tx, _ = paid(shop, w)
    assert redeem(shop, w, tx).status_code == 200


def test_stranger_with_the_public_tx_hash_cannot_redeem(shop, buyer):
    tx, _ = paid(shop, buyer)
    stranger = Wallet.create()
    r = redeem(shop, stranger, tx)
    assert r.status_code == 403 and "key that made the payment" in r.get_json()["reason"]
    assert shop.served["pricey"] == 0


def test_stranger_claiming_the_buyers_public_key_cannot_sign_for_it(shop, buyer):
    tx, _ = paid(shop, buyer)
    stranger = Wallet.create()
    real = json.loads(base64.b64decode(make_receipt_header(
        stranger, path="/pricey", merchant_address=shop.merchant, network="xrpl:1", transaction=tx)))
    real["publicKey"] = buyer.public_key  # the buyer's public key is on the ledger for anyone to copy
    forged = base64.b64encode(json.dumps(real).encode()).decode()
    r = shop.client.get("/pricey", headers={"PAYMENT-RECEIPT": forged})
    assert r.status_code == 403 and "signature" in r.get_json()["reason"]


def test_receipt_for_another_route_cannot_be_moved(shop, buyer):
    tx, _ = paid(shop, buyer, "/cheap")
    # signed honestly for /cheap but sent to /pricey
    r = redeem(shop, buyer, tx, path="/pricey", sign_path="/cheap")
    assert r.status_code == 403
    # signed for /pricey: the signature is fine but the PAYMENT was for /cheap
    r = redeem(shop, buyer, tx, path="/pricey")
    assert r.status_code == 403 and "different route" in r.get_json()["reason"]
    assert shop.served["pricey"] == 0


def test_receipt_cannot_be_moved_to_another_site(shop, buyer):
    tx, _ = paid(shop, buyer)
    assert redeem(shop, buyer, tx, merchant="rOtherMerchant").status_code == 403
    assert redeem(shop, buyer, tx, network="xrpl:0").status_code == 403


def test_overheard_receipt_goes_stale(shop, buyer):
    tx, _ = paid(shop, buyer)
    assert redeem(shop, buyer, tx, timestamp=int(time.time()) - 400).status_code == 403
    assert redeem(shop, buyer, tx, timestamp=int(time.time()) + 400).status_code == 403
    assert redeem(shop, buyer, tx, timestamp=int(time.time()) - 200).status_code == 200


def test_tampered_tx_hash(shop, buyer):
    tx, _ = paid(shop, buyer)
    body = json.loads(base64.b64decode(make_receipt_header(
        buyer, path="/pricey", merchant_address=shop.merchant, network="xrpl:1", transaction=tx)))
    body["transaction"] = ("0" if tx[0] != "0" else "1") + tx[1:]
    r = shop.client.get("/pricey", headers={"PAYMENT-RECEIPT": base64.b64encode(json.dumps(body).encode()).decode()})
    assert r.status_code == 403


def test_unknown_unvalidated_or_failed_payment(shop, buyer):
    assert redeem(shop, buyer, "A" * 64).status_code == 403
    req = shop.challenge("/pricey")
    h = shop.ledger.add_blob(sign_payment(buyer, req), validated=False)
    assert redeem(shop, buyer, h).status_code == 403
    req = shop.challenge("/pricey")
    h = shop.ledger.add_blob(sign_payment(buyer, req), result="tecPATH_DRY")
    assert redeem(shop, buyer, h).status_code == 403
    assert shop.served["pricey"] == 0


def test_direct_payment_with_a_made_up_memo_is_not_a_receipt(shop, buyer):
    req = shop.challenge("/pricey")
    blob = sign_payment(buyer, req, memo="/pricey::v1.0123456789ABCDEF.9999999999." + "A" * 32,
                        invoice_id="/pricey::v1.0123456789ABCDEF.9999999999." + "A" * 32)
    h = shop.ledger.add_blob(blob)
    assert redeem(shop, buyer, h).status_code == 403


def test_receipt_window(buyer):
    shop = Shop(receipt_ttl_seconds=60)
    shop.ledger.close_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)
    tx, _ = paid(shop, buyer)
    r = redeem(shop, buyer, tx)
    assert r.status_code == 403 and "expired" in r.get_json()["reason"]
    forever = Shop(receipt_ttl_seconds=None, ledger=shop.ledger, merchant=shop.merchant)
    assert redeem(forever, buyer, tx).status_code == 200


@pytest.mark.parametrize("bad", ["x", base64.b64encode(b"{}").decode(),
                                 base64.b64encode(json.dumps({"v": 1, "transaction": "zz"}).encode()).decode(),
                                 base64.b64encode(json.dumps({"v": 1, "transaction": "A" * 64, "publicKey": "02" + "A" * 64,
                                                              "timestamp": "1", "signature": "AB" * 36}).encode()).decode()])
def test_garbage_receipts(shop, bad):
    r = shop.client.get("/pricey", headers={"PAYMENT-RECEIPT": bad})
    assert r.status_code == 403 and shop.served["pricey"] == 0


# ---- the dashboard reads the same ledger proof ----------------------------

class AccountTxLedger(FakeLedger):
    def request(self, req):
        from xrpl.models.requests import AccountTx
        from conftest import FakeResponse
        if isinstance(req, AccountTx):
            return FakeResponse({"transactions": list(self.txs.values())})
        return super().request(req)


def test_dashboard_counts_only_real_sales(buyer, monkeypatch):
    ledger = AccountTxLedger()
    shop = Shop(ledger=ledger)
    for _ in range(3):
        paid(shop, buyer)
    paid(shop, buyer, "/rl")
    # noise that must NOT count:
    req = shop.challenge("/pricey")
    ledger.add_blob(sign_payment(buyer, req), result="tecPATH_DRY")                    # failed on ledger
    ledger.add_blob(sign_payment(buyer, req, memo="/pricey::v1.0123456789ABCDEF.1.%s" % ("A" * 32)))  # forged memo
    ledger.add_blob(sign_payment(buyer, shop.challenge("/pricey")), delivered="1")     # delivered less
    ledger.add_blob(sign_payment(buyer, shop.challenge("/pricey")), validated=False)   # not validated
    monkeypatch.setattr("flask_x402_xrpl.dashboard.JsonRpcClient", lambda url: ledger)
    rows = fetch_ledger_settlements("unused", shop.merchant, shop.pw.source_tag, signer=shop.pw.signer)
    assert sorted(r["route"] for r in rows) == ["/pricey", "/pricey", "/pricey", "/rl"]
    assert all(r["payer"] == buyer.classic_address for r in rows)


def test_dashboard_ignores_payments_to_other_wallets(buyer, monkeypatch):
    from conftest import ISSUER
    ledger = AccountTxLedger()
    shop = Shop(ledger=ledger)
    ledger.add_blob(sign_payment(buyer, shop.challenge("/pricey"), destination=ISSUER))
    monkeypatch.setattr("flask_x402_xrpl.dashboard.JsonRpcClient", lambda url: ledger)
    assert fetch_ledger_settlements("unused", shop.merchant, shop.pw.source_tag, signer=shop.pw.signer) == []


def test_per_route_receipt_windows(buyer):
    """A newsletter bought once is readable forever; a pay-per-call API
    only lets you recover a dropped answer; receipts can be off entirely."""
    from flask import Flask
    from flask_x402_xrpl import FOREVER, XRPLPaywall
    from conftest import FakeFacilitator, SECRET
    from xrpl.wallet import Wallet
    ledger = FakeLedger()
    ledger.close_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3 * 365)
    merchant = Wallet.create().classic_address
    pw = XRPLPaywall(merchant_address=merchant, network="xrpl:1", facilitator_url="http://x", invoice_secret=SECRET,
                     facilitator=FakeFacilitator(), ledger_client=ledger)
    app = Flask(__name__)

    @app.route("/newsletter/2026-12")
    @pw.require(xrp="0.001", receipt_ttl_seconds=FOREVER)
    def issue():
        return {"issue": "December"}

    @app.route("/api/call")
    @pw.require(xrp="0.000001")
    def call():
        return {"ok": 1}

    @app.route("/strict")
    @pw.require(xrp="0.000001", receipt_ttl_seconds=0)
    def strict():
        return {"ok": 1}

    c = app.test_client()

    def buy_and_redeem(path):
        from x402_xrpl.types import PaymentRequirements
        req = PaymentRequirements.from_dict(c.get(path).get_json()["accepts"][0])
        r = c.get(path, headers={"PAYMENT-SIGNATURE": header_for(req, sign_payment(buyer, req))})
        assert r.status_code == 200
        tx = json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))["transaction"]
        h = make_receipt_header(buyer, path=path, merchant_address=merchant, network="xrpl:1", transaction=tx)
        return c.get(path, headers={"PAYMENT-RECEIPT": h})

    assert buy_and_redeem("/newsletter/2026-12").status_code == 200   # paid 3 years ago, still readable
    assert buy_and_redeem("/api/call").status_code == 403             # default window long gone
    assert buy_and_redeem("/strict").status_code == 403               # receipts off


def test_bad_receipt_setting_fails_at_startup():
    from flask_x402_xrpl import XRPLPaywall
    from conftest import SECRET
    pw = XRPLPaywall(merchant_address="rM", network="xrpl:1", facilitator_url="http://x", invoice_secret=SECRET)
    for bad in (-1, 1.5, "1h"):
        with pytest.raises(ValueError):
            pw.require(xrp="1", receipt_ttl_seconds=bad)
