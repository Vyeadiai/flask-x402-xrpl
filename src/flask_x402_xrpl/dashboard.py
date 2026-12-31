"""The bundled earnings dashboard. Queries the REAL ledger for what actually
settled - not an off-chain database. The route and the price come straight
from the transaction's on-chain Memo (the payer library writes our signed
invoice id there verbatim), and the invoice signature is re-checked against
what the ledger says was delivered. The chain alone is the source of truth:
no persistent store to keep in sync, nothing that can drift.
"""
import datetime
from decimal import Decimal
from flask import Blueprint, render_template_string
from xrpl.account import get_balance
from xrpl.clients import JsonRpcClient
from xrpl.models.requests import AccountTx
from x402_xrpl.xrpl_currency import display_currency_code

from .invoices import InvalidInvoice, InvoiceSigner
from .ledger import verify_ledger_payment

EXPLORERS = {"xrpl:0": "https://livenet.xrpl.org", "xrpl:1": "https://testnet.xrpl.org", "xrpl:2": "https://devnet.xrpl.org"}

TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>x402 Earnings</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0f1115; --fg: #e4e6eb; --heading: #fff; --muted: #8a8f98;
      --card-bg: #171a21; --border: #2a2d35; --row-border: #22252c;
      --accent: #4ade80; --link: #6ab0ff; --dim: #666; --btn-hover: #22252c;
    }
    :root.light {
      color-scheme: light;
      --bg: #f5f6f8; --fg: #1a1d23; --heading: #000; --muted: #5a5f6a;
      --card-bg: #ffffff; --border: #dcdfe4; --row-border: #e8eaed;
      --accent: #16803c; --link: #0b63c5; --dim: #8a8f98; --btn-hover: #ececef;
    }
    body {
      font-family: sans-serif; max-width: 800px; margin: 40px auto; padding: 0 16px;
      background: var(--bg); color: var(--fg);
    }
    h2 { color: var(--heading); }
    .hint { color: var(--muted); font-size: 13px; margin-bottom: 20px; }
    .controls { display: flex; gap: 10px; align-items: center; margin-bottom: 20px; }
    .countdown-wrap { position: relative; width: 44px; height: 44px; flex: none; }
    .countdown-ring {
      position: absolute; inset: 0; border-radius: 50%;
      background: conic-gradient(var(--accent) 0%, var(--border) 0%);
      transition: background 0.1s linear;
    }
    .refresh-btn {
      position: absolute; inset: 3px; border-radius: 50%;
      background: var(--card-bg); border: 1px solid var(--border);
      color: var(--fg); cursor: pointer; font-size: 11px; font-weight: bold;
      display: flex; align-items: center; justify-content: center; padding: 0;
    }
    .refresh-btn:disabled { cursor: not-allowed; opacity: 0.5; }
    .refresh-btn:not(:disabled):hover { background: var(--btn-hover); }
    .totals { display: flex; gap: 16px; margin-bottom: 24px; }
    .total-card { border: 1px solid var(--border); background: var(--card-bg); border-radius: 8px; padding: 16px; flex: 1; }
    .total-card .amount { font-size: 24px; font-weight: bold; color: var(--accent); }
    table { width: 100%; border-collapse: collapse; }
    th, td { text-align: left; padding: 8px; border-bottom: 1px solid var(--row-border); font-size: 13px; }
    th { color: var(--muted); text-transform: uppercase; font-size: 11px; }
    tr:hover td { background: var(--card-bg); }
    a { color: var(--link); }
    .empty { color: var(--dim); padding: 20px 0; }
    .unknown { color: var(--dim); font-style: italic; }
    button.toggle {
      background: var(--card-bg); color: var(--fg); border: 1px solid var(--border);
      border-radius: 6px; padding: 6px 14px; cursor: pointer; font-size: 13px;
    }
    button.toggle:hover { background: var(--btn-hover); }
  </style>
</head>
<body>
  <h2>x402 Earnings</h2>
  <div class="hint">Source: the real XRP Ledger (account_tx for {{ merchant_address }}), not a local log - this survives restarts and can't drift from reality.</div>

  <div class="controls">
    <button id="unit-toggle" class="toggle" onclick="toggleUnits()">Show in drops</button>
    <button id="theme-toggle" class="toggle" onclick="toggleTheme()">Light mode</button>
    <div class="countdown-wrap" title="Auto-refreshes every 60s - click to refresh now">
      <div id="countdown-ring" class="countdown-ring"></div>
      <button id="refresh-btn" class="refresh-btn" onclick="manualRefresh()" disabled>
        <span id="countdown-number">60</span>
      </button>
    </div>
  </div>

  <div class="totals">
    <div class="total-card">
      <div class="amount js-amount" data-drops="{{ balance_drops }}">{{ balance_drops }}</div>
      <div><span class="js-unit-label">drops</span> - current wallet balance (right now, on-ledger)</div>
    </div>
    {% for asset, total in totals.items() %}
    <div class="total-card">
      {% if asset == "XRP" %}
      <div class="amount js-amount" data-drops="{{ total }}">{{ total }}</div>
      <div>{{ asset }} <span class="js-unit-label">drops</span> settled via x402 (sum of matching payments)</div>
      {% else %}
      <div class="amount">{{ total }}</div>
      <div>{{ asset }} settled via x402 (sum of matching payments)</div>
      {% endif %}
    </div>
    {% endfor %}
    {% if not totals %}<div class="empty">No settlements found on-ledger yet.</div>{% endif %}
  </div>

  <table>
    <tr><th>When</th><th>Route</th><th>Amount (<span class="js-unit-label">drops</span>)</th><th>Payer</th><th>Transaction</th></tr>
    {% for r in records %}
    <tr>
      <td>{{ r.when }}</td>
      <td>{{ r.route }}</td>
      <td{% if r.is_xrp %} class="js-amount" data-drops="{{ r.amount }}"{% endif %}>{{ r.display_amount }}</td>
      <td>{{ r.payer }}</td>
      <td><a href="{{ explorer }}/transactions/{{ r.hash }}" target="_blank">{{ r.hash[:12] }}...</a></td>
    </tr>
    {% endfor %}
  </table>

  <script>
    let showingXRP = true;  // default view - drops are the wire unit, not what a human wants to read
    function applyUnits() {
      document.querySelectorAll('.js-amount').forEach(el => {
        const drops = Number(el.dataset.drops);
        el.textContent = showingXRP ? (drops / 1_000_000).toFixed(6) : drops;
      });
      document.querySelectorAll('.js-unit-label').forEach(el => {
        el.textContent = showingXRP ? 'XRP' : 'drops';
      });
      document.getElementById('unit-toggle').textContent = showingXRP ? 'Show in drops' : 'Show in XRP';
    }
    function toggleUnits() {
      showingXRP = !showingXRP;
      applyUnits();
    }
    applyUnits();  // apply the default immediately on load, not just after a click

    function applyTheme(light) {
      document.documentElement.classList.toggle('light', light);
      document.getElementById('theme-toggle').textContent = light ? 'Dark mode' : 'Light mode';
    }
    function toggleTheme() {
      const nowLight = !document.documentElement.classList.contains('light');
      applyTheme(nowLight);
      try { localStorage.setItem('x402-dashboard-theme', nowLight ? 'light' : 'dark'); } catch (e) {}
    }
    (function () {
      let saved = null;
      try { saved = localStorage.getItem('x402-dashboard-theme'); } catch (e) {}
      applyTheme(saved === 'light');
    })();

    // Auto-refresh ring: fills clockwise from 12 o'clock, full circle = reload.
    // Manual click works too, but is locked for the first few seconds after
    // every load so it can't be hammered.
    const REFRESH_SECONDS = 60;
    const PROTECT_SECONDS = 7;
    const startTime = Date.now();
    const ring = document.getElementById('countdown-ring');
    const refreshBtn = document.getElementById('refresh-btn');
    const countdownNumber = document.getElementById('countdown-number');

    function tickCountdown() {
      const elapsedSec = (Date.now() - startTime) / 1000;
      const pct = Math.min(100, (elapsedSec / REFRESH_SECONDS) * 100);
      ring.style.background = `conic-gradient(var(--accent) ${pct}%, var(--border) ${pct}%)`;
      countdownNumber.textContent = Math.max(0, Math.ceil(REFRESH_SECONDS - elapsedSec));

      if (elapsedSec >= REFRESH_SECONDS) {
        location.reload();
        return;
      }
      if (refreshBtn.disabled && elapsedSec >= PROTECT_SECONDS) {
        refreshBtn.disabled = false;
      }
      requestAnimationFrame(tickCountdown);
    }
    function manualRefresh() {
      if (refreshBtn.disabled) return;
      location.reload();
    }
    requestAnimationFrame(tickCountdown);
  </script>
</body>
</html>
"""


def fetch_ledger_settlements(rpc_url: str, merchant_address: str, source_tag: int, limit: int = 50,
                             *, signer: InvoiceSigner) -> list[dict]:
    """Query the real ledger for confirmed Payments to this merchant. A row
    only counts when the ledger's own record proves it: the payment
    succeeded, and it carries an invoice id this server signed for the
    exact amount the ledger says was delivered. A stranger can still send
    you money with a made-up memo, but it won't show up as a sale - and a
    payment that failed on-ledger never counts."""
    client = JsonRpcClient(rpc_url)
    result = client.request(
        AccountTx(account=merchant_address, ledger_index_min=-1, ledger_index_max=-1, limit=limit)
    ).result

    settlements = []
    for tx in result.get("transactions", []):
        tx_json = tx.get("tx_json", {})
        if tx_json.get("SourceTag") != source_tag:
            continue  # cheap pre-filter only
        try:
            verified = verify_ledger_payment({**tx, "hash": tx.get("hash")}, signer, route=None)
        except InvalidInvoice:
            continue  # not a sale our paywall issued (or it failed on-ledger)
        meta = tx.get("meta", {})
        settlements.append({
            "hash": verified.transaction,
            "amount": meta.get("delivered_amount"),
            "when": tx.get("close_time_iso"),
            "payer": verified.payer,
            "route": verified.invoice.route,
        })
    return settlements


def register_dashboard(app, paywall, url_prefix: str = "/paywall/admin") -> None:
    """Call once after creating your XRPLPaywall: register_dashboard(app, paywall)."""
    bp = Blueprint("xrpl_paywall_dashboard", __name__)

    @bp.route(url_prefix)
    def dashboard():
        client = JsonRpcClient(paywall.rpc_url)
        balance_drops = get_balance(paywall.merchant_address, client)

        settlements = fetch_ledger_settlements(
            rpc_url=paywall.rpc_url,
            merchant_address=paywall.merchant_address,
            source_tag=paywall.source_tag,
            signer=paywall.signer,
        )

        # XRP amounts are plain drops strings; issued-currency (IOU) amounts
        # come back as {currency, issuer, value} - value is ALREADY human-
        # scaled (e.g. "0.000001" really means $0.000001), no drops-style
        # conversion needed, just a readable currency name instead of a code.
        xrp_total = 0
        iou_totals: dict[str, Decimal] = {}
        enriched = []
        for s in settlements:
            if isinstance(s["amount"], str):
                xrp_total += int(s["amount"])
                enriched.append({**s, "is_xrp": True, "display_amount": s["amount"]})
            else:
                code = display_currency_code(s["amount"]["currency"])
                value = Decimal(s["amount"]["value"])
                iou_totals[code] = iou_totals.get(code, Decimal(0)) + value
                enriched.append({**s, "is_xrp": False, "display_amount": f"{value} {code}"})

        totals = {"XRP": xrp_total} if xrp_total else {}
        totals.update({code: str(total) for code, total in iou_totals.items()})

        enriched.sort(key=lambda r: r["when"] or "", reverse=True)
        return render_template_string(
            TEMPLATE, records=enriched, totals=totals,
            merchant_address=paywall.merchant_address, balance_drops=balance_drops,
            explorer=EXPLORERS.get(paywall.network, EXPLORERS["xrpl:1"]),
        )

    app.register_blueprint(bp)
