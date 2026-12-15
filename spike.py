"""Spike 3: the same proven flow, now via the real reusable decorator
instead of hand-rolled logic. Same behavior, same two wallets, same
facilitator - just packaged properly now.
"""
import os
from flask import Flask
from dotenv import load_dotenv
from flask_x402_xrpl import XRPLPaywall, TESTNET
from flask_x402_xrpl.dashboard import register_dashboard

load_dotenv()

app = Flask(__name__)

paywall = XRPLPaywall(
    merchant_address=os.environ["MERCHANT_XRPL_ADDRESS"],
    **TESTNET,
)
register_dashboard(app, paywall)


@app.route("/api/joke")
@paywall.require(xrp="0.000001")  # same price as before (1 drop) - just unambiguous now
def joke():
    return {"joke": "Why do programmers prefer dark mode? Because light attracts bugs."}


RLUSD_HEX = "524C555344000000000000000000000000000000"  # "RLUSD" - 5 chars, needs 40-hex, not literal text
RLUSD_TESTNET_ISSUER = "rQhWct2fv4Vc4KRjRgMrxa8xPN9Zx9iLKV"


@app.route("/api/fact")
@paywall.require(amount="0.000001", asset=RLUSD_HEX, issuer=RLUSD_TESTNET_ISSUER)  # $0.000001 - lowest meaningful unit
def fact():
    return {"fact": "A group of flamingos is called a flamboyance."}


if __name__ == "__main__":
    app.run(debug=True, port=5002)
