"""Flask extension: charge AI agents per-request in XRP/RLUSD via x402 on
the XRP Ledger.

How a paid request works, and why each step is there:

1. No payment header -> 402 with a SIGNED invoice id (see invoices.py).
   The server stores nothing.
2. Payment header -> the invoice signature is re-checked for THIS route
   and THIS price (a cheap route's invoice can't unlock a pricey route),
   the facilitator checks the signed payment matches the price exactly,
   then the SERVER submits the payment to the ledger itself. The ledger
   accepts a given signed payment only once, so only the first request
   wins - a copy of a payment taken off the public ledger is refused.
3. The answer is served only after the payment is validated on the ledger
   and re-checked from the ledger's own record (right wallet, right amount
   delivered, our invoice).
4. Connection dropped after paying? Send a PAYMENT-RECEIPT signed with the
   paying wallet's key (see receipts.py). The ledger is the receipt.
"""
from __future__ import annotations

import base64
import json
import os
import time
import warnings
from decimal import Decimal
from functools import wraps
from typing import Callable

from flask import jsonify, request
from xrpl.clients import JsonRpcClient
from x402_xrpl.facilitator import FacilitatorClient, FacilitatorClientOptions
from x402_xrpl.types import PaymentPayload, PaymentRequired, PaymentRequirements, ResourceInfo

from .invoices import (
    InvalidInvoice,
    InvoiceSigner,
    Price,
    route_from_invoice_id,
)
from .ledger import (
    ACCEPTED_SUBMIT_RESULTS,
    ALREADY_USED_RESULTS,
    LedgerError,
    fetch_tx,
    submit_blob,
    tx_hash_of_blob,
    verify_ledger_payment,
    wait_until_validated,
)
from .receipts import RECEIPT_HEADER, InvalidReceipt, check_receipt_signature, make_receipt_header, parse_receipt

__all__ = [
    "XRPLPaywall", "TESTNET", "MAINNET", "Price", "InvalidInvoice", "InvalidReceipt",
    "make_receipt_header", "route_from_invoice_id", "SECRET_ENV_VAR", "FOREVER",
]

# x402-xrpl's own documented default analytics SourceTag (see their README).
# A cheap pre-filter only - it is NOT what proves a payment is ours (anyone
# can reuse a plain integer). The signed invoice id is the proof.
DEFAULT_SOURCE_TAG = 804681468
INVOICE_TTL_SECONDS = 900
PAYMENT_TIMEOUT_SECONDS = 60  # how long a buyer has to sign; bound on-ledger via LastLedgerSequence
DEFAULT_RECEIPT_TTL_SECONDS = 300  # pay-per-call default: recover a dropped answer, not buy an hour of calls
FOREVER = None
_PAYWALL_DEFAULT = object()
SECRET_ENV_VAR = "X402_INVOICE_SECRET"

# Ready-made argument bundles so you never have to retype these exact strings
# yourself - use like XRPLPaywall(**TESTNET, merchant_address=...). We got
# "network" wrong once already (xrpl:testnet instead of xrpl:1) before these
# existed - that's exactly the kind of typo this is for.
TESTNET = {
    "network": "xrpl:1",
    "facilitator_url": "https://xrpl-facilitator-testnet.t54.ai",
    "rpc_url": "https://s.altnet.rippletest.net:51234",
}
MAINNET = {
    "network": "xrpl:0",
    "facilitator_url": "https://xrpl-facilitator-mainnet.t54.ai",
    # Public, free, full-history node (XRP Ledger Foundation) - fine for
    # getting started, but not meant for sustained production traffic; run
    # your own node or a paid provider for real business use.
    "rpc_url": "https://xrplcluster.com/",
}


def _load_secret(secret: str | bytes | None) -> tuple[bytes, bool]:
    """Returns (secret bytes, was it generated just now)."""
    if secret is None:
        secret = os.environ.get(SECRET_ENV_VAR)
    if secret is None or secret == "":
        return InvoiceSigner.random_secret(), True
    if isinstance(secret, str):
        try:
            raw = bytes.fromhex(secret)
        except ValueError:
            raw = secret.encode("utf-8")
        return raw, False
    return bytes(secret), False


class XRPLPaywall:
    """Configured once per Flask app, then used to decorate individual routes.

    Example:
        paywall = XRPLPaywall(
            merchant_address=os.environ["MERCHANT_XRPL_ADDRESS"],
            **TESTNET,
        )

        @app.route("/api/joke")
        @paywall.require(xrp="0.001")
        def joke():
            return {"joke": "..."}

    Set X402_INVOICE_SECRET (64 hex chars: python -c "import secrets;print(secrets.token_hex(32))")
    so invoices and the dashboard keep working across restarts and servers.
    """

    def __init__(
        self,
        *,
        merchant_address: str,
        facilitator_url: str,
        network: str,
        rpc_url: str = "https://s.altnet.rippletest.net:51234",  # testnet default - pass your own for mainnet
        source_tag: int = DEFAULT_SOURCE_TAG,
        invoice_secret: str | bytes | None = None,
        invoice_ttl_seconds: int = INVOICE_TTL_SECONDS,
        receipt_ttl_seconds: int | None = DEFAULT_RECEIPT_TTL_SECONDS,
        settle_timeout_seconds: float = 75.0,
        facilitator: FacilitatorClient | None = None,
        ledger_client: JsonRpcClient | None = None,
    ) -> None:
        self.merchant_address = merchant_address
        self.network = network
        self.rpc_url = rpc_url
        self.source_tag = source_tag
        self.invoice_ttl_seconds = invoice_ttl_seconds
        self.receipt_ttl_seconds = receipt_ttl_seconds
        self.settle_timeout_seconds = settle_timeout_seconds
        self.facilitator = facilitator or FacilitatorClient(FacilitatorClientOptions(base_url=facilitator_url))
        self.ledger = ledger_client or JsonRpcClient(rpc_url)
        secret, generated = _load_secret(invoice_secret)
        if generated:
            warnings.warn(
                f"flask-x402-xrpl: no invoice secret set ({SECRET_ENV_VAR}). Using a random one for "
                "this process only: unpaid invoices die on restart and the dashboard can only "
                "recognise payments made since this process started. Fine for a quick test, set it for real use.",
                stacklevel=2,
            )
        self.signer = InvoiceSigner(secret, merchant_address=merchant_address, network=network)

    # ---- building the price a route asks for --------------------------------

    def _requirements(self, price: Price, invoice_id: str) -> PaymentRequirements:
        """Deterministic: the same price + invoice id always gives the exact
        same requirements, so the server can rebuild what it issued instead
        of remembering it (or trusting the client's copy)."""
        extra = {"invoiceId": invoice_id, "sourceTag": self.source_tag}
        if price.issuer is not None:
            extra["issuer"] = price.issuer  # required for any non-XRP (IOU) asset - see x402_xrpl's README
        return PaymentRequirements(
            scheme="exact",
            network=self.network,
            amount=price.amount,
            asset=price.asset,
            pay_to=self.merchant_address,
            max_timeout_seconds=PAYMENT_TIMEOUT_SECONDS,
            extra=extra,
        )

    def _challenge(self, price: Price, description: str, error: str | None = None):
        invoice_id = self.signer.issue(request.path, price, self.invoice_ttl_seconds)
        challenge = PaymentRequired(
            x402_version=2,
            resource=ResourceInfo(url=request.url, description=description),
            accepts=[self._requirements(price, invoice_id)],
        ).to_dict()
        if error:
            challenge["error"] = error
        return jsonify(challenge), 402

    def _serve(self, view_func, args, kwargs, transaction: str, payer: str | None):
        view_result = view_func(*args, **kwargs)
        response = jsonify(view_result) if not hasattr(view_result, "headers") else view_result
        wire = {"success": True, "transaction": transaction, "network": self.network}
        if payer:
            wire["payer"] = payer
        response.headers["PAYMENT-RESPONSE"] = base64.b64encode(json.dumps(wire).encode()).decode()
        return response

    # ---- the decorator --------------------------------------------------------

    def require(
        self, *, xrp: str | None = None, amount: str | None = None, asset: str = "XRP", issuer: str | None = None,
        receipt_ttl_seconds=_PAYWALL_DEFAULT,
    ) -> Callable:
        """Decorator factory - price is per-route, everything else is shared.

        Pass xrp="0.001" for a human XRP amount - we convert to drops for you.
        This is the recommended way to price an XRP route; "amount" alone is
        easy to misread as XRP when it's actually drops (1 XRP = 1,000,000
        drops), which is exactly the kind of mistake that costs real money.

        Pass amount=... directly only when you need the asset's raw native
        unit - drops for XRP, or the decimal value string for an issued
        currency like RLUSD (which is NOT in drops - see x402_xrpl's README).

        For any non-XRP asset (an IOU like RLUSD), issuer=... is required -
        XRPL identifies an issued currency by (currency code, issuer address)
        together, not the currency code alone.

        receipt_ttl_seconds: how long after paying the buyer can come back
        with a receipt and get this route again. A receipt unlocks the ROUTE,
        not one saved response, so on a pay-per-call API keep it short (the
        paywall default, 5 minutes: enough to recover a dropped answer).
        For something bought once and kept, like a newsletter issue, pass
        receipt_ttl_seconds=FOREVER. Pass 0 to turn receipts off.
        """
        if xrp is not None:
            if amount is not None:
                raise ValueError("pass either xrp=... or amount=..., not both")
            if asset != "XRP":
                raise ValueError("xrp=... implies the XRP asset - pass amount=... directly for other assets")
            drops = Decimal(xrp) * 1_000_000
            if drops != drops.to_integral_value() or drops < 1:
                raise ValueError(f"xrp={xrp!r} is not a whole number of drops (1 drop = 0.000001 XRP)")
            amount = str(int(drops))
        elif amount is None:
            raise ValueError(
                'must pass xrp="0.001" (human XRP, recommended) or '
                'amount="1000" (raw drops for XRP, or the native decimal value for an issued currency)'
            )

        if asset != "XRP" and issuer is None:
            raise ValueError(f'asset={asset!r} is an issued currency - must also pass issuer="r..." (its XRPL address)')
        if asset == "XRP" and (not str(amount).isdigit() or int(amount) < 1):
            raise ValueError(f"amount={amount!r} for XRP must be a whole number of drops, at least 1")
        price = Price(amount=str(amount), asset=asset, issuer=issuer)
        route_receipt_ttl = self.receipt_ttl_seconds if receipt_ttl_seconds is _PAYWALL_DEFAULT else receipt_ttl_seconds
        if route_receipt_ttl is not None and (type(route_receipt_ttl) is not int or route_receipt_ttl < 0):
            raise ValueError("receipt_ttl_seconds must be a whole number of seconds >= 0, or FOREVER")
        price.canonical()  # fail at import time on a bad currency code, not on the first paying request

        def decorator(view_func: Callable) -> Callable:
            @wraps(view_func)
            def wrapped(*args, **kwargs):
                receipt_header = request.headers.get(RECEIPT_HEADER)
                if receipt_header:
                    return self._handle_receipt(receipt_header, price, route_receipt_ttl, view_func, args, kwargs)
                payment_header = request.headers.get("PAYMENT-SIGNATURE")
                if not payment_header:
                    return self._challenge(price, view_func.__name__)
                return self._handle_payment(payment_header, price, view_func, args, kwargs)

            return wrapped

        return decorator

    # ---- paying ---------------------------------------------------------------

    def _handle_payment(self, payment_header: str, price: Price, view_func, args, kwargs):
        try:
            payload = PaymentPayload.from_dict(json.loads(base64.b64decode(payment_header, validate=True)))
        except Exception as e:  # any malformed header is the client's problem, never a 500
            return jsonify({"error": f"invalid payment header: {e}"}), 400
        body = payload.payload if isinstance(payload.payload, dict) else {}
        invoice_id, blob = body.get("invoiceId"), body.get("signedTxBlob")
        if not isinstance(invoice_id, str) or not invoice_id:
            return jsonify({"error": "missing invoiceId"}), 400
        if not isinstance(blob, str) or not blob:
            return jsonify({"error": "missing signedTxBlob"}), 400

        # 1. Is this an invoice WE signed, for THIS route, at THIS price, still fresh?
        try:
            self.signer.verify(invoice_id, price, route=request.path)
        except InvalidInvoice as e:
            return self._challenge(price, view_func.__name__, error=f"invalid invoice: {e}")
        requirements = self._requirements(price, invoice_id)  # rebuilt, never the client's copy

        # 2. Does the signed payment pay exactly that? (amount, wallet, currency, invoice binding)
        try:
            result = self.facilitator.verify(payment_header=payment_header, payment_requirements=requirements)
        except Exception as e:
            return jsonify({"error": f"facilitator unreachable: {e}"}), 502
        if not result.is_valid:
            return jsonify({"error": "invalid payment", "reason": result.invalid_reason}), 402

        # 3. Hand it to the ledger ourselves. The ledger takes a signed payment once.
        try:
            tx_hash = tx_hash_of_blob(blob)
        except Exception as e:
            return jsonify({"error": f"payment blob does not decode: {e}"}), 400
        try:
            engine = submit_blob(self.ledger, blob)
        except LedgerError as e:
            return jsonify({"error": str(e)}), 502
        if engine in ALREADY_USED_RESULTS:
            return jsonify({
                "error": "this payment was already used",
                "transaction": tx_hash,
                "hint": f"if you made this payment and never got the answer, send a {RECEIPT_HEADER} header",
            }), 409
        if engine not in ACCEPTED_SUBMIT_RESULTS:
            return jsonify({"error": "ledger refused the payment", "reason": engine}), 402

        # 4. Wait for the ledger to validate it, then check the ledger's own record.
        try:
            tx = wait_until_validated(self.ledger, tx_hash, timeout_seconds=self.settle_timeout_seconds)
        except LedgerError as e:
            return jsonify({"error": str(e), "transaction": tx_hash}), 502
        if tx is None:
            return jsonify({
                "error": "payment not confirmed in time",
                "transaction": tx_hash,
                "hint": f"if it lands, send a {RECEIPT_HEADER} header to get the answer",
            }), 504
        try:
            verified = verify_ledger_payment(tx, self.signer, route=request.path, expected_invoice_id=invoice_id)
        except InvalidInvoice as e:
            return jsonify({"error": "payment did not check out on the ledger", "reason": str(e),
                            "transaction": tx_hash}), 402

        return self._serve(view_func, args, kwargs, verified.transaction or tx_hash, verified.payer)

    # ---- receipts -------------------------------------------------------------

    def _handle_receipt(self, header: str, price: Price, ttl, view_func, args, kwargs):
        if ttl == 0:
            return jsonify({"error": "receipts are turned off for this route - pay again"}), 403
        try:
            receipt = parse_receipt(header)
            check_receipt_signature(receipt, method=request.method, path=request.path,
                                    merchant_address=self.merchant_address, network=self.network)
        except InvalidReceipt as e:
            return jsonify({"error": "invalid receipt", "reason": str(e)}), 403
        try:
            tx = fetch_tx(self.ledger, receipt.transaction)
        except LedgerError as e:
            return jsonify({"error": str(e)}), 502
        if tx is None or not tx.get("validated"):
            return jsonify({"error": "invalid receipt", "reason": "transaction is not validated on the ledger"}), 403
        try:
            verified = verify_ledger_payment(tx, self.signer, route=request.path)
        except InvalidInvoice as e:
            return jsonify({"error": "invalid receipt", "reason": str(e)}), 403
        if not verified.signing_public_key or verified.signing_public_key.upper() != receipt.public_key:
            return jsonify({"error": "invalid receipt",
                            "reason": "receipt was not signed by the key that made the payment"}), 403
        if ttl is not None:
            if verified.closed_at is None:
                return jsonify({"error": "invalid receipt", "reason": "ledger gave no close time"}), 403
            age = time.time() - verified.closed_at.timestamp()
            if age > ttl:
                return jsonify({"error": "invalid receipt", "reason": "receipt expired - pay again"}), 403
        return self._serve(view_func, args, kwargs, verified.transaction, verified.payer)
