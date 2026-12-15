"""Flask extension: charge AI agents per-request in XRP/RLUSD via x402 on
the XRP Ledger. Generalizes the exact flow proven in spike.py - nothing here
is new logic, just the same steps made reusable across any route.
"""
import base64
import json
import uuid
from decimal import Decimal
from functools import wraps
from typing import Callable

from flask import request, jsonify
from x402_xrpl.types import PaymentRequired, PaymentRequirements, ResourceInfo, PaymentPayload
from x402_xrpl.facilitator import FacilitatorClient, FacilitatorClientOptions

from .storage import InMemoryInvoiceStore

# x402-xrpl's own documented default analytics SourceTag (see their README).
# Their FastAPI helper auto-injects this; we do it explicitly since we build
# PaymentRequirements ourselves. Kept as a cheap pre-filter, but it is NOT
# what proves a payment is ours - it's a plain integer anyone could reuse.
DEFAULT_SOURCE_TAG = 804681468
INVOICE_TTL_SECONDS = 900

# The route lives INSIDE the invoice id, which the payer library writes
# on-chain verbatim as the Memo - this is what makes the ledger alone enough
# to answer "which route was this for", no off-chain database required.
INVOICE_ID_SEPARATOR = "::"


def make_invoice_id(route: str) -> str:
    return f"{route}{INVOICE_ID_SEPARATOR}{uuid.uuid4().hex.upper()}"


def route_from_invoice_id(invoice_id: str) -> str | None:
    if INVOICE_ID_SEPARATOR not in invoice_id:
        return None
    return invoice_id.split(INVOICE_ID_SEPARATOR, 1)[0]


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


class XRPLPaywall:
    """Configured once per Flask app, then used to decorate individual routes.

    Example:
        paywall = XRPLPaywall(
            merchant_address=os.environ["MERCHANT_XRPL_ADDRESS"],
            facilitator_url="https://xrpl-facilitator-testnet.t54.ai",
            network="xrpl:1",
        )

        @app.route("/api/joke")
        @paywall.require(xrp="0.001")
        def joke():
            return {"joke": "..."}
    """

    def __init__(
        self,
        *,
        merchant_address: str,
        facilitator_url: str,
        network: str,
        rpc_url: str = "https://s.altnet.rippletest.net:51234",  # testnet default - pass your own for mainnet
        source_tag: int = DEFAULT_SOURCE_TAG,
        invoice_store: InMemoryInvoiceStore | None = None,
    ) -> None:
        self.merchant_address = merchant_address
        self.network = network
        self.rpc_url = rpc_url
        self.source_tag = source_tag
        self.facilitator = FacilitatorClient(FacilitatorClientOptions(base_url=facilitator_url))
        self.invoice_store = invoice_store or InMemoryInvoiceStore()

    def _issue_requirements(self, amount: str, asset: str, route: str, issuer: str | None) -> PaymentRequirements:
        # The route is encoded INTO the invoice id itself - the payer library
        # writes this on-chain verbatim as the transaction's Memo (confirmed by
        # decoding a real one earlier this session), so the dashboard can read
        # the route straight off the ledger. No off-chain database needed for
        # that - only a short-lived record here, to stop the same invoice
        # being redeemed twice inside its ~60s window.
        invoice_id = make_invoice_id(route)
        extra = {"invoiceId": invoice_id, "sourceTag": self.source_tag}
        if issuer is not None:
            extra["issuer"] = issuer  # required for any non-XRP (IOU) asset - see x402_xrpl's README
        reqs = PaymentRequirements(
            scheme="exact",
            network=self.network,
            amount=amount,
            asset=asset,
            pay_to=self.merchant_address,
            max_timeout_seconds=60,
            extra=extra,
        )
        self.invoice_store.put(invoice_id, reqs, INVOICE_TTL_SECONDS)
        return reqs

    def require(
        self, *, xrp: str | None = None, amount: str | None = None, asset: str = "XRP", issuer: str | None = None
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
        """
        if xrp is not None:
            if amount is not None:
                raise ValueError("pass either xrp=... or amount=..., not both")
            if asset != "XRP":
                raise ValueError("xrp=... implies the XRP asset - pass amount=... directly for other assets")
            amount = str(int(Decimal(xrp) * 1_000_000))
        elif amount is None:
            raise ValueError(
                'must pass xrp="0.001" (human XRP, recommended) or '
                'amount="1000" (raw drops for XRP, or the native decimal value for an issued currency)'
            )

        if asset != "XRP" and issuer is None:
            raise ValueError(f'asset={asset!r} is an issued currency - must also pass issuer="r..." (its XRPL address)')

        def decorator(view_func: Callable) -> Callable:
            @wraps(view_func)
            def wrapped(*args, **kwargs):
                payment_header = request.headers.get("PAYMENT-SIGNATURE")

                if not payment_header:
                    reqs = self._issue_requirements(amount, asset, route=request.path, issuer=issuer)
                    challenge = PaymentRequired(
                        x402_version=2,
                        resource=ResourceInfo(url=request.url, description=view_func.__name__),
                        accepts=[reqs],
                    )
                    return jsonify(challenge.to_dict()), 402

                try:
                    decoded = json.loads(base64.b64decode(payment_header))
                    payload = PaymentPayload.from_dict(decoded)
                except Exception as e:
                    return jsonify({"error": f"invalid payment header: {e}"}), 400

                invoice_id = payload.payload.get("invoiceId") if isinstance(payload.payload, dict) else None
                if not invoice_id:
                    return jsonify({"error": "missing invoiceId"}), 400

                requirements = self.invoice_store.get(invoice_id)
                if requirements is None:
                    return jsonify({"error": "unknown or expired invoice"}), 400

                try:
                    result = self.facilitator.verify(payment_header=payment_header, payment_requirements=requirements)
                except Exception as e:
                    return jsonify({"error": f"facilitator unreachable: {e}"}), 502

                if not result.is_valid:
                    return jsonify({"error": "invalid payment", "reason": result.invalid_reason}), 402

                try:
                    settlement = self.facilitator.settle(payment_header=payment_header, payment_requirements=requirements)
                except Exception as e:
                    return jsonify({"error": f"facilitator unreachable during settle: {e}"}), 502

                if not settlement.success:
                    return jsonify({"error": "settlement failed", "reason": settlement.error_reason}), 402

                self.invoice_store.consume(invoice_id)

                view_result = view_func(*args, **kwargs)
                response = jsonify(view_result) if not hasattr(view_result, "headers") else view_result
                settlement_wire = {
                    "success": settlement.success,
                    "transaction": settlement.transaction,
                    "network": settlement.network,
                }
                if settlement.payer:
                    settlement_wire["payer"] = settlement.payer
                response.headers["PAYMENT-RESPONSE"] = base64.b64encode(
                    json.dumps(settlement_wire).encode()
                ).decode()
                return response

            return wrapped

        return decorator
