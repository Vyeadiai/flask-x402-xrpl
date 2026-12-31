import base64
import json
import threading
import warnings

import pytest

from flask_x402_xrpl import XRPLPaywall, SECRET_ENV_VAR
from conftest import Shop, FakeLedger, SECRET, header_for, sign_payment, RLUSD, ISSUER


def test_402_hands_out_a_signed_invoice_and_stores_nothing(shop):
    req = shop.challenge("/pricey")
    assert req.amount == "10" and req.pay_to == shop.merchant
    assert req.invoice_id().startswith("/pricey::v1.")
    assert not hasattr(shop.pw, "invoice_store")
    assert shop.ledger.submits == []


def test_honest_payment_is_served_once(shop, buyer):
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json() == {"content": "PRICEY SECRET"}
    receipt = json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))
    assert receipt["success"] and receipt["payer"] == buyer.classic_address and len(receipt["transaction"]) == 64
    assert shop.served["pricey"] == 1 and len(shop.ledger.submits) == 1


def test_rlusd_payment(shop, buyer):
    req = shop.challenge("/rl")
    assert req.extra["issuer"] == ISSUER and req.asset == RLUSD
    r = shop.pay("/rl", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 200 and shop.served["rl"] == 1


def test_same_payment_twice_is_refused(shop, buyer):
    req = shop.challenge("/pricey")
    h = header_for(req, sign_payment(buyer, req))
    assert shop.pay("/pricey", h).status_code == 200
    r = shop.pay("/pricey", h)
    assert r.status_code == 409 and "already used" in r.get_json()["error"]
    assert shop.served["pricey"] == 1


def test_copy_from_public_ledger_on_a_restarted_or_second_server_is_refused(buyer):
    ledger = FakeLedger()  # the shared, public ledger
    a = Shop(ledger=ledger)
    req = a.challenge("/pricey")
    h = header_for(req, sign_payment(buyer, req))
    assert a.pay("/pricey", h).status_code == 200
    b = Shop(ledger=ledger, merchant=a.merchant)  # restart, or another server, same secret
    r = b.pay("/pricey", h)
    assert r.status_code == 409 and b.served["pricey"] == 0


def test_invoice_from_one_server_works_on_another_with_the_same_secret(buyer):
    ledger = FakeLedger()
    a = Shop(ledger=ledger)
    b = Shop(ledger=ledger, merchant=a.merchant)
    req = a.challenge("/pricey")
    r = b.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 200 and b.served["pricey"] == 1


def test_cheap_invoice_cannot_unlock_pricey_route(shop, buyer):
    # this was a REAL bug in 0.1.0: we reproduced it on testnet
    req = shop.challenge("/cheap")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 402 and "different route" in r.get_json()["error"]
    assert shop.served["pricey"] == 0 and shop.ledger.submits == []


def test_invoice_rewritten_to_point_at_pricey_route_fails_signature(shop, buyer):
    req = shop.challenge("/cheap")
    forged = req.invoice_id().replace("/cheap::", "/pricey::")
    d = req.to_dict(); d["extra"]["invoiceId"] = forged
    from x402_xrpl.types import PaymentRequirements
    req2 = PaymentRequirements.from_dict(d)
    r = shop.pay("/pricey", header_for(req2, sign_payment(buyer, req2)))
    assert r.status_code == 402 and "signature" in r.get_json()["error"]
    assert shop.served["pricey"] == 0


def test_made_up_invoice_is_refused(shop, buyer):
    from x402_xrpl.types import PaymentRequirements
    req = shop.challenge("/pricey")
    d = req.to_dict(); d["extra"]["invoiceId"] = "/pricey::v1.0123456789ABCDEF.9999999999." + "A" * 32
    req2 = PaymentRequirements.from_dict(d)
    r = shop.pay("/pricey", header_for(req2, sign_payment(buyer, req2)))
    assert r.status_code == 402 and shop.ledger.submits == []


def test_invoice_issued_with_another_secret_is_refused(buyer):
    other = Shop(secret=b"z" * 32)
    shop = Shop(merchant=other.merchant)
    req = other.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 402 and shop.served["pricey"] == 0


def test_expired_invoice(buyer):
    shop = Shop(invoice_ttl_seconds=-1)
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 402 and "expired" in r.get_json()["error"]
    assert r.get_json()["accepts"][0]["extra"]["invoiceId"] != req.invoice_id()  # a fresh one to pay instead


@pytest.mark.parametrize("change", [{"amount": "1"}, {"destination": ISSUER}])
def test_signed_payment_that_pays_less_or_elsewhere(shop, buyer, change):
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req, **change)))
    assert r.status_code == 402 and shop.ledger.submits == [] and shop.served["pricey"] == 0


def test_lower_rlusd_amount(shop, buyer):
    req = shop.challenge("/rl")
    r = shop.pay("/rl", header_for(req, sign_payment(buyer, req, amount="0.000001")))
    assert r.status_code == 402 and shop.served["rl"] == 0


def test_client_edited_price_label_is_ignored(shop, buyer):
    """The server rebuilds the requirements itself; a client 'accepted' copy
    with a lower price doesn't change what's checked."""
    from x402_xrpl.types import PaymentRequirements
    req = shop.challenge("/pricey")
    d = req.to_dict(); d["amount"] = "1"
    cheap_label = PaymentRequirements.from_dict(d)
    blob = sign_payment(buyer, cheap_label)
    r = shop.pay("/pricey", header_for(cheap_label, blob))
    assert r.status_code == 402 and shop.served["pricey"] == 0


def test_facilitator_down_or_invalid_means_nothing_is_submitted(shop, buyer):
    for mode, code in [("down", 502), ("invalid", 402)]:
        shop.facilitator.force = mode
        req = shop.challenge("/pricey")
        r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
        assert r.status_code == code
    assert shop.ledger.submits == [] and shop.served["pricey"] == 0


def test_facilitator_wrong_but_ledger_check_still_stops_it(shop, buyer):
    """Defense in depth: even if the facilitator wrongly approves a short
    payment, nothing is served unless the ledger shows the right amount."""
    shop.facilitator.verify = lambda **k: __import__("x402_xrpl.types", fromlist=["x"]).PaymentVerifyResponse(is_valid=True)
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req, amount="1")))
    assert r.status_code == 402 and "ledger" in r.get_json()["error"]
    assert shop.served["pricey"] == 0


def test_partial_payment_delivering_less_is_refused(shop, buyer):
    shop.ledger.delivered_override = "1"
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 402 and shop.served["pricey"] == 0


@pytest.mark.parametrize("engine,code", [("tecPATH_DRY", 402), ("temBAD_AMOUNT", 402), ("tefALREADY", 409)])
def test_ledger_refuses_submit(shop, buyer, engine, code):
    shop.ledger.submit_result = engine
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == code and shop.served["pricey"] == 0


def test_payment_that_fails_on_ledger(shop, buyer):
    shop.ledger.final_result = "tecPATH_DRY"
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 402 and shop.served["pricey"] == 0


def test_ledger_down(shop, buyer):
    req = shop.challenge("/pricey")
    shop.ledger.down = True
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 502 and shop.served["pricey"] == 0


def test_not_confirmed_in_time_gives_the_hash_for_a_receipt(buyer):
    shop = Shop(settle_timeout_seconds=0)
    shop.ledger.validate = False
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req)))
    assert r.status_code == 504 and len(r.get_json()["transaction"]) == 64
    assert shop.served["pricey"] == 0


@pytest.mark.parametrize("bad", ["not base64!!", base64.b64encode(b"{}").decode(),
                                 base64.b64encode(b"[1,2]").decode(), ""])
def test_garbage_headers(shop, bad):
    r = shop.client.get("/pricey", headers={"PAYMENT-SIGNATURE": bad})
    assert r.status_code in (400, 402) and shop.served["pricey"] == 0


def test_race_same_payment_sent_20_times_at_once(shop, buyer):
    req = shop.challenge("/pricey")
    h = header_for(req, sign_payment(buyer, req))
    codes = []

    def go():
        with shop.app.test_client() as c:
            codes.append(c.get("/pricey", headers={"PAYMENT-SIGNATURE": h}).status_code)

    threads = [threading.Thread(target=go) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200] + [409] * 19
    assert shop.served["pricey"] == 1


def test_100_buyers_100_answers(shop):
    from xrpl.wallet import Wallet
    for _ in range(100):
        w = Wallet.create()
        req = shop.challenge("/cheap")
        assert shop.pay("/cheap", header_for(req, sign_payment(w, req))).status_code == 200
    assert shop.served["cheap"] == 100 and len(shop.ledger.txs) == 100


def test_secret_from_env_and_warning_without_one(monkeypatch):
    monkeypatch.setenv(SECRET_ENV_VAR, SECRET.hex())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        a = XRPLPaywall(merchant_address="rM", network="xrpl:1", facilitator_url="http://x")
    monkeypatch.delenv(SECRET_ENV_VAR)
    with pytest.warns(UserWarning, match="no invoice secret"):
        XRPLPaywall(merchant_address="rM", network="xrpl:1", facilitator_url="http://x")
    b = XRPLPaywall(merchant_address="rM", network="xrpl:1", facilitator_url="http://x", invoice_secret=SECRET)
    from flask_x402_xrpl import Price
    inv = a.signer.issue("/r", Price("1", "XRP"), 60)
    b.signer.verify(inv, Price("1", "XRP"))


@pytest.mark.parametrize("kw", [{"xrp": "0.0000015"}, {"xrp": "0"}, {"amount": "1.5"}, {"amount": "0"},
                                {"amount": "1", "asset": RLUSD}, {"xrp": "1", "amount": "1"}, {},
                                {"amount": "1", "asset": "RLUSD", "issuer": "rA"}])
def test_bad_prices_fail_at_startup(kw):
    pw = XRPLPaywall(merchant_address="rM", network="xrpl:1", facilitator_url="http://x", invoice_secret=SECRET)
    with pytest.raises(ValueError):
        pw.require(**kw)


def test_facilitator_wrong_about_the_wallet_ledger_check_still_stops_it(shop, buyer):
    from x402_xrpl.types import PaymentVerifyResponse
    shop.facilitator.verify = lambda **k: PaymentVerifyResponse(is_valid=True)
    req = shop.challenge("/pricey")
    r = shop.pay("/pricey", header_for(req, sign_payment(buyer, req, destination=ISSUER)))
    assert r.status_code == 402 and "different wallet" in r.get_json()["reason"]
    assert shop.served["pricey"] == 0
