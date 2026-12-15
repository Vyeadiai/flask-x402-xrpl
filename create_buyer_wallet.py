"""One-time setup: create a funded TESTNET wallet to act as the 'buyer' (the
agent paying for the joke). Seed is written straight to .env - never printed.
Testnet only. Never do this with a real-money mainnet seed this casually.
"""
from xrpl.clients import JsonRpcClient
from xrpl.wallet import generate_faucet_wallet
from xrpl.account import get_balance

client = JsonRpcClient("https://s.altnet.rippletest.net:51234")

print("Requesting a funded testnet wallet from the faucet...")
wallet = generate_faucet_wallet(client)

with open(".env", "a") as f:
    f.write(f"\nBUYER_XRPL_SEED={wallet.seed}\n")
    f.write(f"BUYER_XRPL_ADDRESS={wallet.address}\n")

balance = get_balance(wallet.address, client)
print(f"Address : {wallet.address}")
print(f"Balance : {balance / 1_000_000} XRP")
print("Seed saved to .env as BUYER_XRPL_SEED - not shown here.")
