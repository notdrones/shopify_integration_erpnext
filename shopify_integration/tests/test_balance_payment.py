"""
test_balance_payment.py — a partially paid Shopify order whose balance is paid
later must (a) get a second Payment Entry for the DELTA only and (b) have its
Sales Order payment terms switched to the "paid" template.

Run WITHOUT a bench, from the app root:

    python -m unittest shopify_integration.tests.test_balance_payment -v
"""

import sys
import types
import unittest
from unittest import mock

from shopify_integration.tests import frappe_stub

frappe_stub.install()

import frappe  # noqa: E402

# erpnext is not installed here; payment_entry.py imports get_payment_entry at
# module level, so give it a stand-in before balance_payment pulls it in.
for _n in ("erpnext", "erpnext.accounts", "erpnext.accounts.doctype",
           "erpnext.accounts.doctype.payment_entry"):
    sys.modules.setdefault(_n, types.ModuleType(_n))
_pe_mod = types.ModuleType("erpnext.accounts.doctype.payment_entry.payment_entry")
_pe_mod.get_payment_entry = lambda *a, **k: None
sys.modules.setdefault(_pe_mod.__name__, _pe_mod)

from shopify_integration.tests.frappe_stub import FakeSettings  # noqa: E402
from shopify_integration.utils import balance_payment as bp  # noqa: E402


class FakeSO:
    def __init__(self, **kw):
        self.__dict__.update(dict(
            name="SO-0001", docstatus=1, grand_total=1000.0, rounded_total=1000.0,
            base_grand_total=1000.0, base_rounded_total=1000.0,
            advance_paid=400.0, transaction_date="2026-09-01",
            payment_terms_template="Partial Terms",
        ))
        self.__dict__.update(kw)

    def get(self, k, d=None):
        return self.__dict__.get(k, d)

    def reload(self):
        return self


def _settings(**over):
    s = FakeSettings()
    s._values.update({
        "payment_terms_paid": "Paid Terms",
        "payment_terms_partial": "Partial Terms",
        "enable_payment_entry": 1,
    })
    s._values.update(over)
    return s


def _order(status="paid", total="1000.00", outstanding="0.00"):
    return {"id": 99, "name": "#1042", "financial_status": status,
            "total_price": total, "total_outstanding": outstanding}


PAYU_TXN = {"id": 1, "kind": "sale", "status": "success", "amount": "600.00",
            "gateway": "Cards, UPI, NB by PayU India",
            "created_at": "2026-11-14T22:00:06+05:30"}


class BalanceDue(unittest.TestCase):
    def test_delta_is_cumulative_paid_minus_already_allocated(self):
        self.assertEqual(bp.balance_due(_order(), 400.0), 600.0)

    def test_nothing_due_when_fully_allocated(self):
        self.assertEqual(bp.balance_due(_order(), 1000.0), 0.0)

    def test_never_negative(self):
        self.assertEqual(bp.balance_due(_order(), 1200.0), 0.0)


class ProcessBalancePayment(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()
        self.so = FakeSO()
        patches = [
            mock.patch.object(bp, "_find_sales_order", return_value=self.so),
            mock.patch.object(bp, "_allocated_to_so", return_value=400.0),
            mock.patch.object(bp, "create_payment_entry_from_shopify",
                              return_value="ACC-PAY-1"),
            mock.patch.object(bp, "apply_paid_terms", return_value=True),
            mock.patch.object(bp, "_find_sales_invoice", return_value=None),
            mock.patch.object(bp, "_allocated_to_si", return_value=0.0),
            mock.patch.object(bp, "_find_balance_transaction", return_value=PAYU_TXN),
        ]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        (self.find, self.alloc, self.create_pe, self.terms,
         self.find_si, self.alloc_si, self.find_txn) = started

    def test_creates_delta_pe_then_switches_terms(self):
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["payment_entry"], "ACC-PAY-1")
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 600.0)
        self.terms.assert_called_once()

    def test_invoice_exists_pe_targets_invoice_and_both_get_paid_terms(self):
        si = FakeSO(name="SINV-1", doctype="Sales Invoice",
                    outstanding_amount=600.0)
        self.find_si.return_value = si
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["sales_invoice"], "SINV-1")
        kw = self.create_pe.call_args.kwargs
        self.assertIs(kw["target"], si)
        self.assertEqual(kw["amount_paid"], 600.0)
        self.assertEqual(self.terms.call_count, 2)

    def test_live_shape_first_pe_on_invoice_is_not_double_counted(self):
        # Seen live (#7742): 8,000 collected, PE references the SI (not the SO),
        # SO.advance_paid is also 8,000.  Balance must be 32,000, not 24,000.
        self.so.advance_paid = 8000.0
        self.alloc.return_value = 0.0
        self.alloc_si.return_value = 8000.0
        self.find_si.return_value = FakeSO(
            name="NG2627-3637", doctype="Sales Invoice", outstanding_amount=32000.0)
        bp.process_balance_payment(
            _order(total="40000.00"), _settings())
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 32000.0)

    def test_invoice_outstanding_caps_the_payment(self):
        self.find_si.return_value = FakeSO(
            name="SINV-1", doctype="Sales Invoice", outstanding_amount=250.0)
        bp.process_balance_payment(_order(), _settings())
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 250.0)

    def test_invoice_already_settled_no_pe_but_terms_fixed(self):
        self.find_si.return_value = FakeSO(
            name="SINV-1", doctype="Sales Invoice", outstanding_amount=0.0)
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.create_pe.assert_not_called()
        self.assertEqual(self.terms.call_count, 2)

    def test_no_invoice_pe_targets_sales_order(self):
        bp.process_balance_payment(_order(), _settings())
        self.assertIs(self.create_pe.call_args.kwargs["target"], self.so)

    def test_balance_transaction_is_passed_to_the_payment_entry(self):
        bp.process_balance_payment(_order(), _settings())
        self.assertIs(self.create_pe.call_args.kwargs["gateway_txn"], PAYU_TXN)
        self.find_txn.assert_called_once()
        self.assertEqual(self.find_txn.call_args.args[2], 600.0)

    def test_no_matching_shopify_transaction_means_no_payment_entry(self):
        # never guess the gateway/account for real money
        self.find_txn.return_value = None
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.assertIn("transaction", r["reason"])
        self.create_pe.assert_not_called()
        self.terms.assert_not_called()

    def test_skips_when_order_not_fully_paid(self):
        r = bp.process_balance_payment(
            _order("partially_paid", outstanding="300"), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()
        self.terms.assert_not_called()

    def test_skips_when_no_sales_order(self):
        self.find.return_value = None
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_skips_draft_sales_order(self):
        self.find.return_value = FakeSO(docstatus=0)
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_replay_is_idempotent_no_second_pe(self):
        self.alloc.return_value = 1000.0
        self.find.return_value = FakeSO(payment_terms_template="Paid Terms")
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_terms_still_fixed_if_pe_exists_but_terms_stale(self):
        # crash between PE and terms update: the retry must finish the job
        self.alloc.return_value = 1000.0
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.create_pe.assert_not_called()
        self.terms.assert_called_once()

    def test_pe_disabled_does_nothing(self):
        r = bp.process_balance_payment(_order(), _settings(enable_payment_entry=0))
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()
        self.terms.assert_not_called()

    def test_pe_failure_does_not_switch_terms(self):
        self.create_pe.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            bp.process_balance_payment(_order(), _settings())
        self.terms.assert_not_called()

    def test_pe_skipped_returns_empty_does_not_switch_terms(self):
        self.create_pe.return_value = ""
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.terms.assert_not_called()


class ApplyPaidTerms(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()
        mod = types.ModuleType("erpnext.controllers.accounts_controller")
        mod.get_payment_terms = (
            lambda template, posting_date=None, grand_total=None,
            base_grand_total=None, **k: [
                {"payment_term": "Immediate", "invoice_portion": 100,
                 "payment_amount": grand_total,
                 "base_payment_amount": base_grand_total,
                 "due_date": posting_date}
            ]
        )
        for n in ("erpnext", "erpnext.controllers"):
            sys.modules.setdefault(n, types.ModuleType(n))
        sys.modules["erpnext.controllers.accounts_controller"] = mod
        self.addCleanup(sys.modules.pop,
                        "erpnext.controllers.accounts_controller", None)
        frappe_stub.set_doc("Sales Order", "SO-0001",
                            {"payment_terms_template": "Partial Terms"})

    def test_rewrites_template_and_schedule_without_permission_checks(self):
        so = FakeSO(advance_paid=1000.0)
        self.assertTrue(bp.apply_paid_terms(so, _settings()))
        self.assertIn(
            ("Payment Schedule",
             {"parent": "SO-0001", "parenttype": "Sales Order"}),
            frappe_stub.DELETES)
        self.assertEqual(
            frappe_stub.get_doc_values("Sales Order", "SO-0001")
            ["payment_terms_template"], "Paid Terms")
        row = frappe_stub.INSERTS[-1]
        self.assertEqual(row["doctype"], "Payment Schedule")
        self.assertEqual(row["parent"], "SO-0001")
        self.assertEqual(row["parentfield"], "payment_schedule")
        self.assertEqual(row["payment_amount"], 1000.0)

    def test_invoice_schedule_rebuilt_on_sales_invoice(self):
        si = FakeSO(name="SINV-1", doctype="Sales Invoice",
                    posting_date="2026-09-02", outstanding_amount=0.0,
                    payment_terms_template="Partial Terms")
        frappe_stub.set_doc("Sales Invoice", "SINV-1",
                            {"payment_terms_template": "Partial Terms"})
        self.assertTrue(bp.apply_paid_terms(si, _settings()))
        self.assertIn(("Payment Schedule",
                       {"parent": "SINV-1", "parenttype": "Sales Invoice"}),
                      frappe_stub.DELETES)
        row = frappe_stub.INSERTS[-1]
        self.assertEqual(row["parenttype"], "Sales Invoice")
        self.assertEqual(
            frappe_stub.get_doc_values("Sales Invoice", "SINV-1")
            ["payment_terms_template"], "Paid Terms")

    def test_noop_when_already_on_paid_terms(self):
        so = FakeSO(payment_terms_template="Paid Terms")
        self.assertFalse(bp.apply_paid_terms(so, _settings()))
        self.assertEqual(frappe_stub.DELETES, [])

    def test_noop_when_no_paid_template_configured(self):
        self.assertFalse(
            bp.apply_paid_terms(FakeSO(), _settings(payment_terms_paid="")))
        self.assertEqual(frappe_stub.DELETES, [])


if __name__ == "__main__":
    unittest.main()


class RetryOrderRoutesBalanceTopics(unittest.TestCase):
    """The Retry Order button on an orders/paid log must run the balance flow,
    not replay Sales Order creation (which would just report 'duplicate')."""

    def setUp(self):
        frappe_stub.reset()
        from shopify_integration.shopify_integration.doctype.shopify_log import (
            shopify_log as sl,
        )
        self.sl = sl
        settings_mod = types.ModuleType(
            "shopify_integration.shopify_integration.doctype.shopify_settings.shopify_settings")
        settings_mod.get_settings_for_store = lambda domain: _settings()
        patched = mock.patch.dict(sys.modules, {settings_mod.__name__: settings_mod})
        patched.start()
        self.addCleanup(patched.stop)

        import json
        self.order = _order()
        frappe_stub.set_doc("Shopify Log", "LOG-1", {
            "name": "LOG-1", "topic": "orders/paid", "status": "Skipped",
            "shop_domain": "notdrones.myshopify.com", "shopify_order_id": "99",
            "erpnext_sales_order": "", "payload": json.dumps(self.order),
            "corrected_payload": "",
        })
        self.get_doc = mock.patch.object(
            frappe, "get_doc",
            side_effect=lambda dt, n=None, **k: types.SimpleNamespace(
                **frappe_stub.get_doc_values(dt, n),
                get=lambda key, d=None: frappe_stub.get_doc_values(dt, n).get(key, d)),
        )
        self.get_doc.start()
        self.addCleanup(self.get_doc.stop)

    def test_balance_topic_runs_balance_flow_and_marks_log_processed(self):
        with mock.patch.object(bp, "process_balance_payment", return_value={
                "status": "processed", "sales_order": "SO-0001",
                "sales_invoice": "SINV-1", "payment_entry": "ACC-PAY-9",
                "terms_changed": True}) as run, \
             mock.patch.object(bp, "create_payment_entry_from_shopify") as pe:
            r = self.sl.retry_order("LOG-1")
        run.assert_called_once()
        self.assertEqual(r["status"], "balance_processed")
        self.assertEqual(r["payment_entry"], "ACC-PAY-9")
        log = frappe_stub.get_doc_values("Shopify Log", "LOG-1")
        self.assertEqual(log["status"], "Processed")
        self.assertEqual(log["erpnext_sales_order"], "SO-0001")

    def test_balance_skip_is_recorded_not_raised(self):
        with mock.patch.object(bp, "process_balance_payment", return_value={
                "status": "skipped", "reason": "nothing to do"}):
            r = self.sl.retry_order("LOG-1")
        self.assertEqual(r["status"], "balance_skipped")
        log = frappe_stub.get_doc_values("Shopify Log", "LOG-1")
        self.assertEqual(log["status"], "Skipped")
        self.assertIn("nothing to do", log["error_message"])

    def test_balance_failure_marks_log_failed_and_raises(self):
        with mock.patch.object(bp, "process_balance_payment",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(frappe.ValidationError):
                self.sl.retry_order("LOG-1")
        self.assertEqual(
            frappe_stub.get_doc_values("Shopify Log", "LOG-1")["status"], "Failed")


def _txn(amount, gateway, created, kind="sale", status="success", tid=1):
    return {"id": tid, "kind": kind, "status": status, "amount": amount,
            "gateway": gateway, "created_at": created}


class FindBalanceTransaction(unittest.TestCase):
    FIRST = _txn("8000.00", "Cashfree Payments", "2026-11-25T11:00:04+05:30", tid=1)
    BAL = _txn("32000.00", "Cards, UPI, NB by PayU India",
               "2026-11-30T08:38:52+05:30", tid=2)

    def _find(self, txns, due=32000.0):
        with mock.patch.object(bp, "get_order_transactions", return_value=txns):
            return bp._find_balance_transaction(_order(), _settings(), due)

    def test_picks_the_transaction_matching_the_balance_not_the_first_payment(self):
        self.assertIs(self._find([self.FIRST, self.BAL]), self.BAL)

    def test_ignores_failed_and_non_payment_transactions(self):
        failed = _txn("32000.00", "PayU", "2026-11-29T10:00:00+05:30",
                      status="failure", tid=3)
        auth = _txn("32000.00", "PayU", "2026-11-29T11:00:00+05:30",
                    kind="authorization", tid=4)
        self.assertIs(self._find([failed, auth, self.FIRST, self.BAL]), self.BAL)

    def test_latest_wins_when_two_match_the_amount(self):
        older = _txn("32000.00", "PayU", "2026-11-29T10:00:00+05:30", tid=5)
        self.assertIs(self._find([older, self.BAL]), self.BAL)

    def test_none_when_only_the_first_payment_exists(self):
        # balance marked paid by hand in Shopify: no gateway money to attribute
        self.assertIsNone(self._find([self.FIRST]))

    def test_none_when_amount_does_not_match(self):
        self.assertIsNone(self._find([self.FIRST, self.BAL], due=31000.0))

    def test_uses_payload_transactions_without_calling_shopify(self):
        order = dict(_order(), transactions=[self.FIRST, self.BAL])
        with mock.patch.object(bp, "get_order_transactions") as api:
            self.assertIs(bp._find_balance_transaction(order, _settings(), 32000.0), self.BAL)
        api.assert_not_called()


class GatewayForTransaction(unittest.TestCase):
    """The account must follow the transaction that funded the payment."""

    def setUp(self):
        from shopify_integration.utils import payment_entry as pe
        self.pe = pe
        self.settings = _settings(payment_gateway_mapping=[
            {"shopify_gateway": "Cashfree Payments", "tag_contains": "cashfree",
             "mode_of_payment": "Cashfree", "bank_account": "CashFree A/C - NDIPL"},
            {"shopify_gateway": "PAYu", "tag_contains": "payu",
             "mode_of_payment": "PayU", "bank_account": "PayU Payments Private Limited - NDIPL"},
        ])

    def test_payu_transaction_resolves_to_the_payu_account(self):
        mop, acct, gw = self.pe._resolve_gateway_for_transaction(
            "Cards, UPI, NB by PayU India", self.settings)
        self.assertEqual(acct, "PayU Payments Private Limited - NDIPL")
        self.assertEqual(mop, "PayU")

    def test_cashfree_transaction_resolves_to_cashfree(self):
        _m, acct, _g = self.pe._resolve_gateway_for_transaction(
            "Cashfree Payments", self.settings)
        self.assertEqual(acct, "CashFree A/C - NDIPL")

    def test_unknown_gateway_yields_no_account_instead_of_a_guess(self):
        _m, acct, gw = self.pe._resolve_gateway_for_transaction(
            "Some New Gateway", self.settings)
        self.assertEqual(acct, "")
        self.assertEqual(gw, "Some New Gateway")


class PaymentDates(unittest.TestCase):
    def setUp(self):
        from shopify_integration.utils import payment_entry as pe
        self.pe = pe

    def test_transaction_date_is_the_local_date_in_the_timestamp(self):
        txn = {"created_at": "2026-11-14T22:00:06+05:30"}
        self.assertEqual(self.pe._txn_date(txn), "2026-11-14")

    def test_posting_date_never_precedes_the_document_being_paid(self):
        txn = {"created_at": "2026-11-14T22:00:06+05:30"}
        si = FakeSO(doctype="Sales Invoice", posting_date="2026-11-21")
        self.assertEqual(self.pe._payment_posting_date(txn, si), "2026-11-21")

    def test_posting_date_is_the_payment_day_when_later_than_the_document(self):
        txn = {"created_at": "2026-11-30T08:38:52+05:30"}
        so = FakeSO(transaction_date="2026-11-25")
        self.assertEqual(self.pe._payment_posting_date(txn, so), "2026-11-30")

    def test_no_timestamp_leaves_posting_date_alone(self):
        self.assertIsNone(self.pe._payment_posting_date({}, FakeSO()))


class VerifyAgainstGateway(unittest.TestCase):
    """After the entry exists, its amount is checked against the gateway."""

    TXN = {"kind": "sale", "status": "success", "amount": "13599.20",
           "gateway": "Cards, UPI, NB by PayU India",
           "created_at": "2026-11-14T22:00:06+05:30"}

    def setUp(self):
        frappe_stub.reset()
        frappe_stub.set_doc("Payment Entry", "ACC-PAY-1", {"paid_amount": 13599.2})
        self.so = FakeSO()

    def test_ok_when_entry_and_gateway_row_agree(self):
        frappe_stub.SQL_RESULTS["FROM `tabGateway Transaction`"] = [{"name": "GT-1"}]
        r = bp.verify_against_gateway("ACC-PAY-1", self.TXN, self.so)
        self.assertTrue(r["ok"])
        self.assertEqual(r["gateway_transactions"], ["GT-1"])
        self.assertEqual(frappe_stub.ERRORS, [])

    def test_flags_entry_amount_that_differs_from_shopify(self):
        frappe_stub.set_doc("Payment Entry", "ACC-PAY-1", {"paid_amount": 13000.0})
        frappe_stub.SQL_RESULTS["FROM `tabGateway Transaction`"] = [{"name": "GT-1"}]
        r = bp.verify_against_gateway("ACC-PAY-1", self.TXN, self.so)
        self.assertFalse(r["ok"])
        self.assertTrue(any("13000.00" in c for c in r["checks"]))
        self.assertEqual(len(frappe_stub.ERRORS), 1)

    def test_flags_missing_gateway_record(self):
        frappe_stub.SQL_RESULTS["FROM `tabGateway Transaction`"] = []
        r = bp.verify_against_gateway("ACC-PAY-1", self.TXN, self.so)
        self.assertFalse(r["ok"])
        self.assertTrue(any("Gateway Transaction" in c for c in r["checks"]))
        self.assertIn("Verification Mismatch", frappe_stub.ERRORS[0][1])

    def test_queries_only_the_matching_gateway_family_and_day(self):
        seen = {}
        orig = frappe.db.sql

        def spy(query, params=None, **k):
            seen.update(params or {})
            return [{"name": "GT-1"}]

        frappe.db.sql = spy
        try:
            bp.verify_against_gateway("ACC-PAY-1", self.TXN, self.so)
        finally:
            frappe.db.sql = orig
        self.assertEqual(seen["provider"], "%payu%")
        self.assertEqual(seen["day"], "2026-11-14")
        self.assertEqual(seen["amount"], 13599.2)


class ApplyPaidTermsPermissions(unittest.TestCase):
    """ERPNext v15's get_payment_terms() refuses unless frappe.session.user is
    privileged (account_perm_check), whatever flags are set.  Seen live on #8145:
    PermissionError 'Not permitted' left the terms unswitched."""

    def setUp(self):
        frappe_stub.reset()
        self.seen_user = []
        seen = self.seen_user

        def fake_terms(template, posting_date=None, grand_total=None,
                       base_grand_total=None, **k):
            seen.append(frappe.session.user)
            if frappe.session.user not in ("Administrator",):
                raise frappe.PermissionError("Not permitted")
            return [{"payment_term": "Immediate", "invoice_portion": 100,
                     "payment_amount": grand_total,
                     "base_payment_amount": base_grand_total,
                     "due_date": posting_date}]

        mod = types.ModuleType("erpnext.controllers.accounts_controller")
        mod.get_payment_terms = fake_terms
        for n in ("erpnext", "erpnext.controllers"):
            sys.modules.setdefault(n, types.ModuleType(n))
        sys.modules["erpnext.controllers.accounts_controller"] = mod
        self.addCleanup(sys.modules.pop,
                        "erpnext.controllers.accounts_controller", None)
        frappe_stub.set_doc("Sales Order", "SO-0001",
                            {"payment_terms_template": "Partial Terms"})
        self._user = frappe.session.user
        self.addCleanup(setattr, frappe.session, "user", self._user)

    def test_runs_as_administrator_when_session_user_is_ordinary(self):
        frappe.session.user = "staff@example.com"
        self.assertTrue(bp.apply_paid_terms(FakeSO(advance_paid=1000.0), _settings()))
        self.assertEqual(self.seen_user, ["Administrator"])

    def test_runs_as_administrator_when_guest_webhook_context(self):
        frappe.session.user = "Guest"
        self.assertTrue(bp.apply_paid_terms(FakeSO(advance_paid=1000.0), _settings()))

    def test_session_user_is_restored_afterwards(self):
        frappe.session.user = "staff@example.com"
        bp.apply_paid_terms(FakeSO(advance_paid=1000.0), _settings())
        self.assertEqual(frappe.session.user, "staff@example.com")

    def test_session_user_is_restored_even_if_terms_lookup_fails(self):
        frappe.session.user = "staff@example.com"
        sys.modules["erpnext.controllers.accounts_controller"].get_payment_terms = (
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        with self.assertRaises(RuntimeError):
            bp.apply_paid_terms(FakeSO(advance_paid=1000.0), _settings())
        self.assertEqual(frappe.session.user, "staff@example.com")


class ReconcileStore(unittest.TestCase):
    """Webhooks can be missed (seen live: EB3783, a store that never subscribed
    to orders/paid).  An hourly sweep asks Shopify about every order still on the
    partial terms and runs the same balance flow for any that are now paid."""

    def setUp(self):
        frappe_stub.reset()
        self.orders = {"1": {"id": 1, "name": "#1", "financial_status": "paid"},
                       "2": {"id": 2, "name": "#2",
                             "financial_status": "partially_paid"},
                       "3": {"id": 3, "name": "#3", "financial_status": "paid"}}
        self.candidates = ["1", "2", "3"]
        patches = [
            mock.patch.object(bp, "_partially_paid_order_ids",
                              side_effect=lambda s: list(self.candidates)),
            mock.patch.object(bp, "get_order",
                              side_effect=lambda s, i: self.orders[str(i)]),
            mock.patch.object(bp, "process_balance_payment",
                              return_value={"status": "processed",
                                            "sales_order": "SO-1",
                                            "payment_entry": "PE-1",
                                            "terms_changed": True,
                                            "verification": None}),
        ]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.cands, self.get_order, self.process = started

    def test_only_orders_paid_in_shopify_are_processed(self):
        r = bp.reconcile_store(_settings())
        self.assertEqual(self.process.call_count, 2)
        self.assertEqual([c.args[0]["id"] for c in self.process.call_args_list], [1, 3])
        self.assertEqual(r["processed"], 2)
        self.assertEqual(r["checked"], 3)

    def test_recovered_payment_is_reported_in_error_log(self):
        bp.reconcile_store(_settings())
        titles = [t for _, t in frappe_stub.ERRORS]
        self.assertIn("Shopify: Balance Payment Recovered by Reconciliation", titles)

    def test_commits_after_each_order(self):
        bp.reconcile_store(_settings())
        self.assertGreaterEqual(len(frappe_stub.COMMITS), 2)

    def test_shopify_api_error_on_one_order_does_not_stop_the_rest(self):
        from shopify_integration.utils.shopify_api import ShopifyAPIError
        real = self.get_order.side_effect
        self.get_order.side_effect = (
            lambda s, i: (_ for _ in ()).throw(ShopifyAPIError("down"))
            if str(i) == "1" else real(s, i))
        r = bp.reconcile_store(_settings())
        self.assertEqual(r["errors"], 1)
        self.assertEqual(self.process.call_count, 1)

    def test_processing_failure_on_one_order_does_not_stop_the_rest(self):
        self.process.side_effect = [RuntimeError("boom"), self.process.return_value]
        r = bp.reconcile_store(_settings())
        self.assertEqual(r["errors"], 1)
        self.assertEqual(r["processed"], 1)
        titles = [t for _, t in frappe_stub.ERRORS]
        self.assertTrue(any("Reconciliation Failed" in t for t in titles))

    def test_unmatched_transaction_is_flagged_once_per_day(self):
        self.process.return_value = {
            "status": "skipped",
            "reason": "no successful Shopify transaction matches the balance of "
                      "100.00 for SO-1; record this payment manually"}
        self.candidates = ["1"]
        bp.reconcile_store(_settings())
        bp.reconcile_store(_settings())
        flagged = [t for _, t in frappe_stub.ERRORS if "Needs Manual Entry" in t]
        self.assertEqual(len(flagged), 1)

    def test_ordinary_skips_are_not_noisy(self):
        self.process.return_value = {"status": "skipped",
                                     "reason": "nothing to do for SO-1"}
        bp.reconcile_store(_settings())
        self.assertEqual(frappe_stub.ERRORS, [])

    def test_store_without_paid_template_or_pe_setting_is_not_touched(self):
        for over in ({"payment_terms_paid": ""}, {"payment_terms_partial": ""},
                     {"enable_payment_entry": 0}):
            self.get_order.reset_mock()
            r = bp.reconcile_store(_settings(**over))
            self.assertEqual(r["checked"], 0)
            self.get_order.assert_not_called()


class PartiallyPaidOrderIds(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()

    def test_query_is_scoped_to_store_template_and_recent_window(self):
        with mock.patch.object(frappe.db, "sql", return_value=[("11",), ("12",)]) as q:
            ids = bp._partially_paid_order_ids(_settings())
        self.assertEqual(ids, ["11", "12"])
        sql, params = q.call_args.args
        self.assertIn("tabSales Order", sql)
        self.assertIn("docstatus = 1", sql)
        self.assertEqual(params["store"], "notdrones.myshopify.com")
        self.assertEqual(params["template"], "Partial Terms")
        # cutoff computed in Python (site tz), not with SQL NOW() (UTC on Frappe Cloud)
        self.assertNotIn("NOW()", sql.upper())
        self.assertIn("cutoff", params)


class ReconcileAllStores(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()

    def test_each_enabled_store_is_reconciled_and_one_failure_is_isolated(self):
        docs = {"A": _settings(), "B": _settings()}
        with mock.patch.object(frappe, "get_all", return_value=["A", "B"]), \
             mock.patch.object(frappe, "get_doc",
                               side_effect=lambda dt, n=None, **k: docs[n]), \
             mock.patch.object(bp, "reconcile_store",
                               side_effect=[RuntimeError("boom"),
                                            {"checked": 0, "processed": 0,
                                             "errors": 0}]) as rs:
            bp.reconcile_partial_payments()
        self.assertEqual(rs.call_count, 2)
        self.assertTrue(any("Reconciliation" in t for _, t in frappe_stub.ERRORS))

    def test_is_registered_as_an_hourly_job(self):
        import os
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "hooks.py"), encoding="utf-8") as fh:
            text = fh.read()
        hourly = text.split('"hourly"')[1].split('"daily"')[0]
        self.assertIn(
            "shopify_integration.utils.balance_payment.reconcile_partial_payments",
            hourly)
