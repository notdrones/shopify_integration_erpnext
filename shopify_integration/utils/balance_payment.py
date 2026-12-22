"""
balance_payment.py — handle the balance of a partially paid Shopify order.

Scenario: the customer places an order with a partial payment, the Sales Order
is created with the "partially paid" payment terms and one Payment Entry for the
part collected.  Later the customer pays the rest.  Shopify fires orders/paid
(and orders/updated) with financial_status == "paid".  This module then:

  1. creates a second Payment Entry for the DELTA only
       delta = Shopify cumulative paid (total_price - total_outstanding)
               - what Payment Entries already allocate to the Sales Order
  2. switches the Sales Order to the "paid" payment terms template.

Payment terms on a submitted Sales Order are read-only, so step 2 writes the
template and rebuilds the Payment Schedule directly (frappe.db / db_insert)
instead of going through save(); amounts are unchanged, only the terms are.

Idempotent: a replayed webhook finds nothing left to collect and terms already
switched, and does nothing.  If a previous run created the PE but died before
switching terms, the replay finishes the terms only.
"""

import frappe
from frappe.utils import flt

from shopify_integration.utils.payment_entry import (
    _get_amount_paid,
    create_payment_entry_from_shopify,
)
from shopify_integration.utils.shopify_api import (
    ShopifyAPIError,
    get_order,
    get_order_transactions,
)

_PAISA = 0.01

# How far back the reconciliation sweep looks, and how many orders it asks
# Shopify about per store per run (one API call each; the rest wait for the next hour).
RECONCILE_WINDOW_DAYS = 60
RECONCILE_BATCH = 100


def balance_due(order: dict, allocated: float) -> float:
    """Amount Shopify has collected that no Payment Entry covers yet."""
    return max(round(_get_amount_paid(order) - flt(allocated), 2), 0.0)


def process_balance_payment(order: dict, settings) -> dict:
    """
    :return: {"status": "processed"|"skipped", "reason"?, "sales_order"?,
              "payment_entry"?, "terms_changed"?}
    """
    if not settings.get("enable_payment_entry"):
        return _skip("Payment Entry creation is disabled in Shopify Settings")
    if (order.get("financial_status") or "").lower() != "paid":
        return _skip("order is not fully paid")

    so = _find_sales_order(str(order.get("id", "")))
    if not so:
        return _skip("no Sales Order for this Shopify order")
    if so.docstatus != 1:
        return _skip(f"Sales Order {so.name} is not submitted")

    # If the invoice is already raised the balance is allocated against it
    # (the Sales Order is then only a terms-and-history carrier).
    si = _find_sales_invoice(so.name)

    paid_template = settings.get("payment_terms_paid") or ""
    # Once an invoice exists ERPNext re-points the first payment's reference from
    # the SO to the SI, while the SO's advance_paid still counts it — so the two
    # sources overlap and must be compared with max(), never added.
    allocated = _allocated_to_so(so.name) + (_allocated_to_si(si.name) if si else 0.0)
    allocated = max(allocated, flt(so.get("advance_paid")))
    due = balance_due(order, allocated)
    if si:
        # Never allocate more than the invoice can still take.
        due = min(due, flt(si.get("outstanding_amount")))

    docs = [so] + ([si] if si else [])
    terms_current = (not paid_template) or all(
        d.get("payment_terms_template") == paid_template for d in docs
    )

    if due <= _PAISA and terms_current:
        return _skip(f"nothing to do for {so.name}: balance already recorded, terms already paid")

    pe_name = ""
    verification = None
    if due > _PAISA:
        # The transaction that funded THIS payment decides the gateway account,
        # the reference and the date.  No match -> no entry: guessing would post
        # real money to the wrong account.
        txn = _find_balance_transaction(order, settings, due)
        if not txn:
            return _skip(
                f"no successful Shopify transaction matches the balance of {due:.2f} "
                f"for {so.name}; record this payment manually")
        pe_name = create_payment_entry_from_shopify(
            so, order, settings, amount_paid=due, target=si or so, gateway_txn=txn,
        )
        if not pe_name:
            return _skip(f"Payment Entry for {so.name} was not created (see Error Log)")
        verification = verify_against_gateway(pe_name, txn, so)
        for d in docs:
            d.reload()

    terms_changed = False
    for d in docs:
        terms_changed = apply_paid_terms(d, settings) or terms_changed
    return {
        "status": "processed",
        "sales_order": so.name,
        "sales_invoice": si.name if si else "",
        "payment_entry": pe_name,
        "terms_changed": terms_changed,
        "verification": verification,
    }


_PAYMENT_KINDS = ("sale", "capture")


def _find_balance_transaction(order: dict, settings, due: float):
    """
    The successful Shopify transaction that collected the balance, or None.

    Matched on AMOUNT (within a paisa), latest first.  Failed attempts and
    authorizations never count, and neither does the original deposit: it only
    matches when the balance happens to equal it, and then the latest wins.
    None when nothing matches — typically a balance marked paid by hand in
    Shopify, which has no gateway money behind it to attribute.
    """
    txns = order.get("transactions") or get_order_transactions(settings, order.get("id"))
    eligible = [
        t for t in txns
        if isinstance(t, dict)
        and (t.get("kind") or "").strip().lower() in _PAYMENT_KINDS
        and (t.get("status") or "").strip().lower() == "success"
        and abs(flt(t.get("amount")) - flt(due)) <= _PAISA
    ]
    if not eligible:
        return None
    return sorted(eligible, key=lambda t: t.get("created_at") or "")[-1]


def verify_against_gateway(pe_name: str, txn: dict, so) -> dict:
    """
    After the entry exists, confirm its amount against the gateway itself.

    Two independent checks, both recorded, neither able to undo the entry:
      * Shopify: the Payment Entry's paid amount equals the transaction amount.
      * Gateway Transaction (the portal's own record): a Success payment of that
        amount exists for the same gateway on that day.

    A disagreement goes to the Error Log so it cannot pass silently.
    """
    from shopify_integration.utils.gateway_reference import _gateway_family

    amount = flt(txn.get("amount"))
    result = {"shopify_amount": amount, "checks": [], "ok": True}

    pe_amount = flt(frappe.db.get_value("Payment Entry", pe_name, "paid_amount"))
    result["payment_entry_amount"] = pe_amount
    if abs(pe_amount - amount) > _PAISA:
        result["ok"] = False
        result["checks"].append(
            f"Payment Entry {pe_name} is {pe_amount:.2f} but the Shopify "
            f"transaction is {amount:.2f}")

    family = _gateway_family(txn.get("gateway"))
    day = (txn.get("created_at") or "")[:10]
    rows = []
    if day:
        rows = frappe.db.sql(
            """
            SELECT name
            FROM `tabGateway Transaction`
            WHERE provider LIKE %(provider)s
              AND event_type = 'Payment' AND event_status = 'Success'
              AND ABS(gross_amount - %(amount)s) < 0.01
              AND DATE(event_time) = %(day)s
            """,
            {"provider": f"%{family}%" if family else "%", "amount": amount, "day": day},
            as_dict=True,
        )
    result["gateway_transactions"] = [r["name"] for r in rows]
    if not rows:
        result["ok"] = False
        result["checks"].append(
            f"No successful {family or 'gateway'} Gateway Transaction of "
            f"{amount:.2f} found on {day or 'the payment day'}")

    if not result["ok"]:
        frappe.log_error(
            f"Balance payment check failed for {so.name} / {pe_name}:\n"
            + "\n".join(result["checks"]),
            "Shopify: Balance Payment Verification Mismatch",
        )
    return result


def apply_paid_terms(so, settings) -> bool:
    """
    Point a submitted Sales Order (or Sales Invoice) at the "paid" payment terms
    template and rebuild its Payment Schedule.  Bypasses the submitted-doc
    read-only rule.  The doctype is taken from the document itself.

    :return: True if anything was changed.
    """
    template = settings.get("payment_terms_paid") or ""
    if not template or so.get("payment_terms_template") == template:
        return False

    from erpnext.controllers.accounts_controller import get_payment_terms

    doctype = so.get("doctype") or "Sales Order"
    is_invoice = doctype == "Sales Invoice"
    total = flt(so.get("rounded_total")) or flt(so.grand_total)
    base_total = flt(so.get("base_rounded_total")) or flt(so.get("base_grand_total"))
    # ERPNext v15's get_payment_terms() calls account_perm_check(), which reads
    # frappe.session.user and ignores every permission flag — a webhook job runs as
    # Guest, a Retry as whoever clicked.  Same swap as payment_entry.py and
    # sales_invoice.py; restored in `finally` so nothing downstream inherits it.
    _prev_user = frappe.session.user
    try:
        frappe.session.user = "Administrator"
        terms = get_payment_terms(
            template,
            posting_date=so.get("posting_date" if is_invoice else "transaction_date"),
            grand_total=total,
            base_grand_total=base_total,
        )
    finally:
        frappe.session.user = _prev_user

    frappe.db.delete("Payment Schedule", {"parent": so.name, "parenttype": doctype})

    # Whatever has been collected is spread over the new rows in order, so the
    # schedule agrees with advance_paid instead of showing everything unpaid.
    if is_invoice:
        remaining_paid = max(total - flt(so.get("outstanding_amount")), 0.0)
    else:
        remaining_paid = flt(so.get("advance_paid"))
    has_paid_fields = frappe.get_meta("Payment Schedule").has_field("paid_amount")
    for idx, term in enumerate(terms, start=1):
        row = {
            "doctype": "Payment Schedule",
            "parent": so.name,
            "parenttype": doctype,
            "parentfield": "payment_schedule",
            "idx": idx,
            **term,
        }
        if has_paid_fields:
            amount = flt(term.get("payment_amount"))
            paid = min(amount, remaining_paid)
            remaining_paid -= paid
            row["paid_amount"] = paid
            row["outstanding"] = round(amount - paid, 2)
        frappe.get_doc(row).db_insert()

    frappe.db.set_value(
        doctype, so.name, "payment_terms_template", template,
        update_modified=False,
    )
    return True


def run_balance_payment_job(log_name: str, order: dict, shop_domain: str):
    """Background-job entry point enqueued by the webhook."""
    from shopify_integration.shopify_integration.doctype.shopify_settings.shopify_settings import (
        get_settings_for_store,
    )
    from shopify_integration.utils.webhook import update_log_status

    order_id = str(order.get("id", ""))
    try:
        settings = get_settings_for_store(shop_domain)
        if not settings:
            update_log_status(log_name, order_id, "Skipped",
                              error="Store not configured or sync disabled")
            return
        result = process_balance_payment(order, settings)
        if result["status"] == "processed":
            update_log_status(
                log_name, order_id, "Processed", so_name=result["sales_order"],
                error=f"Balance payment: PE {result['payment_entry'] or '-'}, "
                      f"terms changed: {result['terms_changed']}, "
                      f"{describe_verification(result.get('verification'))}",
            )
        else:
            update_log_status(log_name, order_id, "Skipped", error=result["reason"])
        frappe.db.commit()  # nosemgrep: frappe-manual-commit — background job; persist log + PE
    except Exception:
        tb = frappe.get_traceback()
        frappe.db.rollback()
        frappe.log_error(tb, f"Shopify: Balance Payment Failed — order {order_id}")
        update_log_status(log_name, order_id, "Failed", error=tb[-1500:])
        frappe.db.commit()  # nosemgrep: frappe-manual-commit — record the failure


def reconcile_partial_payments():
    """
    Hourly scheduler entry point: the safety net for a missed webhook.

    Shopify delivers orders/paid at most a few times and a store may never have
    subscribed to it at all (Electrobotic hadn't: EB3783 was paid and ERPNext
    never heard).  For every enabled store, ask Shopify about each Sales Order
    still on the partial terms and run the normal balance flow for any that are
    now paid.  process_balance_payment is idempotent, so overlapping with a
    webhook that did arrive is harmless.
    """
    stores = frappe.get_all("Shopify Settings", filters={"enable_sync": 1}, pluck="name")
    for store_name in stores:
        try:
            reconcile_store(frappe.get_doc("Shopify Settings", store_name))
        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                f"Shopify: Balance Reconciliation Error for store {store_name}",
            )


def reconcile_store(settings) -> dict:
    """One store's sweep.  :return: {"checked", "processed", "errors"}"""
    result = {"checked": 0, "processed": 0, "errors": 0}
    if not (settings.get("enable_payment_entry")
            and settings.get("payment_terms_paid")
            and settings.get("payment_terms_partial")):
        return result

    for order_id in _partially_paid_order_ids(settings):
        result["checked"] += 1
        try:
            order = get_order(settings, order_id)
            if (order.get("financial_status") or "").lower() != "paid":
                continue
            outcome = process_balance_payment(order, settings)
            if outcome["status"] == "processed":
                result["processed"] += 1
                frappe.log_error(
                    f"{order.get('name')}: Shopify shows the order paid but no "
                    f"orders/paid webhook was handled.\nSales Order "
                    f"{outcome['sales_order']}, Payment Entry "
                    f"{outcome['payment_entry'] or '-'}, terms changed: "
                    f"{outcome['terms_changed']}, "
                    f"{describe_verification(outcome.get('verification'))}",
                    "Shopify: Balance Payment Recovered by Reconciliation",
                )
            elif "record this payment manually" in outcome.get("reason", ""):
                _flag_manual_entry(order, outcome["reason"])
            frappe.db.commit()  # nosemgrep: frappe-manual-commit — scheduler job; one order's PE must persist before the next
        except Exception:
            result["errors"] += 1
            frappe.db.rollback()
            frappe.log_error(
                frappe.get_traceback(),
                f"Shopify: Balance Reconciliation Failed — order {order_id}",
            )
    return result


def _flag_manual_entry(order: dict, reason: str):
    """
    Money Shopify says arrived but that cannot be attributed to a gateway needs a
    person.  Raised once per order per day so the hourly sweep does not repeat it.
    """
    key = f"shopify_balance_manual_{order.get('id')}"
    if frappe.cache().get_value(key):
        return
    frappe.cache().set_value(key, 1, expires_in_sec=24 * 3600)
    frappe.log_error(
        f"{order.get('name')}: {reason}",
        "Shopify: Balance Payment Needs Manual Entry",
    )


def _partially_paid_order_ids(settings) -> list:
    """
    Shopify order ids of submitted Sales Orders still on this store's partial
    terms, newest first.  The cutoff is computed in Python (site timezone):
    MariaDB's NOW() is UTC on Frappe Cloud and would skew the window.
    """
    from frappe.utils import add_to_date, now_datetime

    rows = frappe.db.sql(
        """
        SELECT shopify_order_id
        FROM `tabSales Order`
        WHERE docstatus = 1
          AND shopify_store = %(store)s
          AND IFNULL(shopify_order_id, '') != ''
          AND payment_terms_template = %(template)s
          AND creation >= %(cutoff)s
        ORDER BY creation DESC
        LIMIT %(batch)s
        """,
        {
            "store": settings.get("shop_domain"),
            "template": settings.get("payment_terms_partial"),
            "cutoff": add_to_date(now_datetime(), days=-RECONCILE_WINDOW_DAYS),
            "batch": RECONCILE_BATCH,
        },
    )
    return [str(r[0]) for r in rows]


def describe_verification(verification) -> str:
    """One line for the Shopify Log: what the gateway cross-check found."""
    if not verification:
        return "gateway check: not run (no new payment)"
    if verification.get("ok"):
        return (f"gateway check OK ({verification['shopify_amount']:.2f} matches "
                f"Shopify and {', '.join(verification['gateway_transactions'])})")
    return "GATEWAY CHECK FAILED: " + "; ".join(verification["checks"])


def _skip(reason: str) -> dict:
    return {"status": "skipped", "reason": reason}


def _find_sales_order(shopify_order_id: str):
    if not shopify_order_id:
        return None
    name = frappe.db.get_value(
        "Sales Order",
        {"shopify_order_id": shopify_order_id, "docstatus": ["!=", 2]},
        "name",
    )
    return frappe.get_doc("Sales Order", name) if name else None


def _find_sales_invoice(so_name: str):
    """The live Sales Invoice raised from this Sales Order, if any."""
    rows = frappe.db.sql(
        """
        SELECT si.name
        FROM `tabSales Invoice` si
        JOIN `tabSales Invoice Item` sii ON sii.parent = si.name
        WHERE sii.sales_order = %s AND si.docstatus = 1
        GROUP BY si.name
        ORDER BY si.creation DESC
        LIMIT 1
        """,
        (so_name,),
    )
    return frappe.get_doc("Sales Invoice", rows[0][0]) if rows else None


def _allocated_to_si(si_name: str) -> float:
    """Total allocated straight to the invoice by live Payment Entries."""
    rows = frappe.db.sql(
        """
        SELECT COALESCE(SUM(per.allocated_amount), 0)
        FROM `tabPayment Entry Reference` per
        JOIN `tabPayment Entry` pe ON pe.name = per.parent
        WHERE per.reference_doctype = 'Sales Invoice'
          AND per.reference_name = %s
          AND pe.docstatus < 2
        """,
        (si_name,),
    )
    return flt(rows[0][0]) if rows else 0.0


def _allocated_to_so(so_name: str) -> float:
    """Total allocated to the SO by live (draft or submitted) Payment Entries."""
    rows = frappe.db.sql(
        """
        SELECT COALESCE(SUM(per.allocated_amount), 0)
        FROM `tabPayment Entry Reference` per
        JOIN `tabPayment Entry` pe ON pe.name = per.parent
        WHERE per.reference_doctype = 'Sales Order'
          AND per.reference_name = %s
          AND pe.docstatus < 2
        """,
        (so_name,),
    )
    return flt(rows[0][0]) if rows else 0.0
