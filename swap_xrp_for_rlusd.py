"""One-time setup: get testnet RLUSD into the BUYER wallet without any wallet
app, by trading a little of its testnet XRP through the public XRP/RLUSD pool
on the XRPL testnet. Needs the RLUSD trust line first (setup_rlusd_trustlines.py).
Seed comes from .env and is never printed. Testnet only, no real money.
"""
import os
from dotenv import load_dotenv
from xrpl.clients import JsonRpcClient
from xrpl.wallet import Wallet
from xrpl.models.transactions import OfferCreate, OfferCreateFlag
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountLines
from xrpl.transaction import submit_and_wait
from xrpl.utils import xrp_to_drops

load_dotenv()

RLUSD_TESTNET_ISSUER = "rpcFL7MzZvGYFCihoUx9nrhhgAp4nSDdvG"  # new issuer after the 2026-11-25 testnet reset
RLUSD_HEX = "524C555344000000000000000000000000000000"
WANT_RLUSD = "5"       # 5 RLUSD = 5 million demo payments at 0.000001 each
MAX_XRP_TO_SPEND = 10  # pool price is ~0.71 RLUSD per XRP, so this costs ~7 XRP

client = JsonRpcClient("https://s.altnet.rippletest.net:51234")
wallet = Wallet.from_seed(os.environ["BUYER_XRPL_SEED"])

trade = OfferCreate(
    account=wallet.address,
    taker_pays=IssuedCurrencyAmount(currency=RLUSD_HEX, issuer=RLUSD_TESTNET_ISSUER, value=WANT_RLUSD),
    taker_gets=xrp_to_drops(MAX_XRP_TO_SPEND),
    flags=OfferCreateFlag.TF_IMMEDIATE_OR_CANCEL,  # trade now or not at all, never leave an open order
)
result = submit_and_wait(trade, client, wallet)
print(f"trade result: {result.result['meta']['TransactionResult']}")

lines = client.request(AccountLines(account=wallet.address, peer=RLUSD_TESTNET_ISSUER)).result["lines"]
print(f"BUYER ({wallet.address}) RLUSD balance: {lines[0]['balance'] if lines else '0'}")
