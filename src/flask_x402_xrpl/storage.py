"""Short-lived invoice storage. The ledger itself is the durable record now -
the route is encoded inside the invoice id, which the payer library writes
on-chain verbatim as the Memo (confirmed by decoding a real one) - so the
dashboard reads history straight from the chain. All this needs to do is
stop the SAME invoice being redeemed twice inside its ~900s window; losing
that on a restart is a low-stakes edge case, not lost history.
"""
import time
from x402_xrpl.types import PaymentRequirements


class InMemoryInvoiceStore:
    """Default store. Swap for a Redis-backed one if you run multiple Flask
    processes and need the replay check shared across them - same three
    methods (put/get/consume), same contract."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[PaymentRequirements, float]] = {}

    def put(self, invoice_id: str, reqs: PaymentRequirements, ttl_seconds: int) -> None:
        self._data[invoice_id] = (reqs, time.time() + ttl_seconds)

    def get(self, invoice_id: str) -> PaymentRequirements | None:
        entry = self._data.get(invoice_id)
        if entry is None:
            return None
        reqs, expires_at = entry
        if time.time() > expires_at:
            del self._data[invoice_id]
            return None
        return reqs

    def consume(self, invoice_id: str) -> None:
        self._data.pop(invoice_id, None)
