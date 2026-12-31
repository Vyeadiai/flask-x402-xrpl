"""LIVE tests: real payments on the XRPL TESTNET (practice money), the real
T54 facilitator, and the official x402 buyer library. Skipped unless you ask:

    X402_LIVE_TESTS=1 uv run pytest -q tests/test_live_testnet.py

Needs BUYER_XRPL_SEED (funded with test XRP + test RLUSD) and
MERCHANT_XRPL_ADDRESS in .env. Never prints a seed.
"""
import base64
import json
import os
import threading

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("X402_LIVE_TESTS") != "1", reason="live testnet tests are opt-in")

if os.environ.get("X402_LIVE_TESTS") == "1":
    from dotenv import load_dotenv
    load_dotenv()

from flask import Flask
from werkzeug.serving import make_server
from xrpl.clients import JsonRpcClient
from xrpl.models.requests import Tx
from xrpl.wallet import Wallet
from x402_xrpl.client.presigned_payment_payer import (
    XRPLPresignedPaymentPayer, XRPLPresignedPaymentPayerOptions, build_payment_header_for_signed_blob)
from x402_xrpl.types import PaymentRequirements

from flask_x402_xrpl import TESTNET, XRPLPaywall, make_receipt_header
from flask_x402_xrpl.dashboard import fetch_ledger_settlements
from flask_x402_xrpl.receipts import find_my_payment

RLUSD = "524C555344000000000000000000000000000000"
ISSUER = "rpcFL7MzZvGYFCihoUx9nrhhgAp4nSDdvG"
SECRET = os.urandom(32)


@pytest.fixture(scope="module")
def env():
    buyer = Wallet.from_seed(os.environ["BUYER_XRPL_SEED"])
    merchant = os.environ["MERCHANT_XRPL_ADDRESS"]
    payer = XRPLPresignedPaymentPayer(XRPLPresignedPaymentPayerOptions(
        wallet=buyer, network="xrpl:1", rpc_url=TESTNET["rpc_url"]))
    return buyer, merchant, payer


def make_shop(merchant):
    pw = XRPLPaywall(merchant_address=merchant, invoice_secret=SECRET, **TESTNET)
    app = Flask(__name__)
    served = {"n": 0}

    @app.route("/cheap")
    @pw.require(xrp="0.000001")
    def cheap():
        served["n"] += 1
        return {"content": "cheap"}

    @app.route("/pricey")
    @pw.require(xrp="0.00001")
    def pricey():
        served["n"] += 1
        return {"content": "PRICEY SECRET"}

    @app.route("/rl")
    @pw.require(amount="0.00001", asset=RLUSD, issuer=ISSUER)
    def rl():
        served["n"] += 1
        return {"content": "RLUSD SECRET"}

    return app, pw, served


def challenge(c, path):
    r = c.get(path)
    assert r.status_code == 402
    return PaymentRequirements.from_dict(r.get_json()["accepts"][0])


def tamper(req, **ch):
    d = req.to_dict()
    for k, v in ch.items():
        if k == "extra":
            d["extra"] = {**d["extra"], **v}
        else:
            d[k] = v
    return PaymentRequirements.from_dict(d)


def tx_of(r):
    return json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))["transaction"]


def test_honest_xrp_then_replay_then_copy_from_ledger_on_a_restarted_server(env):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    c = app.test_client()
    req = challenge(c, "/pricey")
    prep = payer.prepare_payment(req)
    r = c.get("/pricey", headers={"PAYMENT-SIGNATURE": prep.payment_header})
    assert r.status_code == 200, r.get_data(as_text=True)
    tx = tx_of(r)
    # same header again
    r2 = c.get("/pricey", headers={"PAYMENT-SIGNATURE": prep.payment_header})
    assert r2.status_code == 409, r2.get_data(as_text=True)
    # copy the signed payment straight off the PUBLIC ledger, send it to a restarted server
    led = JsonRpcClient(TESTNET["rpc_url"]).request(Tx(transaction=tx, binary=True)).result
    copied = build_payment_header_for_signed_blob(req=req, signed_tx_blob=led["tx_blob"], invoice_id=req.invoice_id())
    app2, _, served2 = make_shop(merchant)
    r3 = app2.test_client().get("/pricey", headers={"PAYMENT-SIGNATURE": copied})
    assert r3.status_code == 409, r3.get_data(as_text=True)
    assert served["n"] == 1 and served2["n"] == 0


def test_honest_rlusd(env):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    c = app.test_client()
    req = challenge(c, "/rl")
    r = c.get("/rl", headers={"PAYMENT-SIGNATURE": payer.prepare_payment(req).payment_header})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json() == {"content": "RLUSD SECRET"}


@pytest.mark.parametrize("name", ["route_swap", "low_amount_label", "low_amount_signed", "wrong_dest",
                                  "xrp_for_rlusd", "low_rlusd", "forged_invoice"])
def test_attacks_are_refused(env, name):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    c = app.test_client()
    path = "/rl" if name in ("xrp_for_rlusd", "low_rlusd") else "/pricey"
    if name == "route_swap":
        req = challenge(c, "/cheap")
        h = payer.prepare_payment(req).payment_header
    else:
        req = challenge(c, path)
        if name == "low_amount_label":
            h = payer.prepare_payment(tamper(req, amount="1")).payment_header
        elif name == "low_amount_signed":
            blob = payer.prepare_payment(tamper(req, amount="1")).signed_tx_blob
            h = build_payment_header_for_signed_blob(req=req, signed_tx_blob=blob, invoice_id=req.invoice_id())
        elif name == "wrong_dest":
            blob = payer.prepare_payment(tamper(req, payTo=ISSUER)).signed_tx_blob
            h = build_payment_header_for_signed_blob(req=req, signed_tx_blob=blob, invoice_id=req.invoice_id())
        elif name == "xrp_for_rlusd":
            h = payer.prepare_payment(tamper(req, asset="XRP", amount="10", extra={"issuer": None})).payment_header
        elif name == "low_rlusd":
            h = payer.prepare_payment(tamper(req, amount="0.000001")).payment_header
        elif name == "forged_invoice":
            h = payer.prepare_payment(tamper(req, extra={"invoiceId": "/pricey::v1.0123456789ABCDEF.9999999999." + "A" * 32})).payment_header
    r = c.get(path, headers={"PAYMENT-SIGNATURE": h})
    assert r.status_code in (400, 402, 409), r.get_data(as_text=True)
    assert served["n"] == 0


def test_race_same_payment_sent_5_times_at_once(env):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    req = challenge(app.test_client(), "/cheap")
    h = payer.prepare_payment(req).payment_header
    codes = []

    def go():
        codes.append(app.test_client().get("/cheap", headers={"PAYMENT-SIGNATURE": h}).status_code)

    ts = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert codes.count(200) == 1, codes
    assert served["n"] == 1


def test_dropped_connection_then_receipt_and_strangers(env):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    c = app.test_client()
    req = challenge(c, "/pricey")
    r = c.get("/pricey", headers={"PAYMENT-SIGNATURE": payer.prepare_payment(req).payment_header})
    assert r.status_code == 200
    # pretend the answer never arrived and we lost the hash too: find it on the ledger
    tx = find_my_payment(TESTNET["rpc_url"], payer_address=buyer.classic_address,
                         merchant_address=merchant, path="/pricey")
    assert tx == tx_of(r)

    def receipt(wallet, path="/pricey", sign_path=None):
        h = make_receipt_header(wallet, path=sign_path or path, merchant_address=merchant,
                                network="xrpl:1", transaction=tx)
        return c.get(path, headers={"PAYMENT-RECEIPT": h})

    ok = receipt(buyer)
    assert ok.status_code == 200 and ok.get_json() == {"content": "PRICEY SECRET"}
    assert receipt(Wallet.create()).status_code == 403              # stranger, own key
    stranger = Wallet.create()
    body = json.loads(base64.b64decode(make_receipt_header(stranger, path="/pricey", merchant_address=merchant,
                                                           network="xrpl:1", transaction=tx)))
    body["publicKey"] = buyer.public_key                            # stranger copies the buyer's public key
    forged = base64.b64encode(json.dumps(body).encode()).decode()
    assert c.get("/pricey", headers={"PAYMENT-RECEIPT": forged}).status_code == 403
    assert receipt(buyer, path="/cheap").status_code == 403         # moved to another route
    # and on a restarted server
    app2, _, _ = make_shop(merchant)
    h = make_receipt_header(buyer, path="/pricey", merchant_address=merchant, network="xrpl:1", transaction=tx)
    assert app2.test_client().get("/pricey", headers={"PAYMENT-RECEIPT": h}).status_code == 200


def test_official_x402_buyer_library_end_to_end(env):
    """The standard client agents actually use, against a real HTTP server."""
    from x402_xrpl.clients import x402_purchase
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    server = make_server("127.0.0.1", 5098, app, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        for path, want in [("/pricey", "PRICEY SECRET"), ("/rl", "RLUSD SECRET")]:
            res = x402_purchase(f"http://127.0.0.1:5098{path}", wallet=buyer,
                                rpc_url=TESTNET["rpc_url"], network_filter="xrpl:1")
            assert res.status == "success", (res.status, res.reason, res.response and res.response.text)
            assert res.response.status_code == 200 and want in res.response.text
            assert res.transaction and len(res.transaction) == 64
    finally:
        server.shutdown()


def test_dashboard_shows_the_new_sales(env):
    buyer, merchant, payer = env
    app, pw, served = make_shop(merchant)
    rows = fetch_ledger_settlements(TESTNET["rpc_url"], merchant, pw.source_tag, signer=pw.signer)
    routes = [r["route"] for r in rows]
    assert "/pricey" in routes and "/rl" in routes, routes
    assert all(r["payer"] == buyer.classic_address for r in rows)
