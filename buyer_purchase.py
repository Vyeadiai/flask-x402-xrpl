"""The 'agent' side: pay for the joke for real, using the buyer wallet.
x402_purchase() does the ENTIRE flow - request, see 402, build a real signed
payment, retry. We don't hand-construct anything here.
"""
import os
from dotenv import load_dotenv
from xrpl.wallet import Wallet
from x402_xrpl.clients import x402_purchase

load_dotenv()

wallet = Wallet.from_seed(os.environ["BUYER_XRPL_SEED"])

result = x402_purchase(
    "http://127.0.0.1:5002/api/joke",
    wallet=wallet,
    rpc_url="https://s.altnet.rippletest.net:51234",
    network_filter="xrpl:1",
)

print("status:", result.status)
print("reason:", result.reason)
print("settled transaction hash:", result.transaction)
print("network:", result.network)
if result.response is not None:
    print("http status:", result.response.status_code)
    print("body:", result.response.text)
