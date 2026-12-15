"""One-time setup: create a funded TESTNET wallet for the MERCHANT (us, the
seller). Separate from the buyer wallet created earlier. Seed goes straight
to .env, never printed.
"""
from xrpl.clients import JsonRpcClient
from xrpl.wallet import generate_faucet_wallet
from xrpl.account import get_balance

client = JsonRpcClient("https://s.altnet.rippletest.net:51234")

print("Requesting a funded testnet wallet from the faucet...")
wallet = generate_faucet_wallet(client)

with open(".env", "a") as f:
    f.write(f"\nMERCHANT_XRPL_SEED={wallet.seed}\n")
    f.write(f"MERCHANT_XRPL_ADDRESS={wallet.address}\n")

balance = get_balance(wallet.address, client)
print(f"Address : {wallet.address}")
print(f"Balance : {balance / 1_000_000} XRP")
print("Seed saved to .env as MERCHANT_XRPL_SEED - not shown here.")
