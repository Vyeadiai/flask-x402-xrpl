"""One-time setup: both wallets need a trustline to RLUSD's testnet issuer
before either can hold/receive it - confirmed from Ripple's own docs, this
is standard XRPL issued-currency mechanics, not an x402-specific thing.
"""
import os
from dotenv import load_dotenv
from xrpl.clients import JsonRpcClient
from xrpl.wallet import Wallet
from xrpl.models.transactions import TrustSet
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.transaction import submit_and_wait

load_dotenv()

RLUSD_TESTNET_ISSUER = "rQhWct2fv4Vc4KRjRgMrxa8xPN9Zx9iLKV"
RLUSD_HEX = "524C555344000000000000000000000000000000"  # "RLUSD" - 5 chars, needs 40-hex, not literal text

client = JsonRpcClient("https://s.altnet.rippletest.net:51234")

for label, seed_env in [("BUYER", "BUYER_XRPL_SEED"), ("MERCHANT", "MERCHANT_XRPL_SEED")]:
    wallet = Wallet.from_seed(os.environ[seed_env])
    trust_set = TrustSet(
        account=wallet.address,
        limit_amount=IssuedCurrencyAmount(
            currency=RLUSD_HEX,
            issuer=RLUSD_TESTNET_ISSUER,
            value="1000000",  # max RLUSD this account will ever hold - plenty for testing
        ),
    )
    result = submit_and_wait(trust_set, client, wallet)
    print(f"{label} ({wallet.address}): {result.result['meta']['TransactionResult']}")
