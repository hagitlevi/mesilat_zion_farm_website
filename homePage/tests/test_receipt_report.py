"""
מספור קבלות ממונה ייעודי (בלי חורים), דוח הכנסות לטווח תאריכים, ייצוא Excel וחיפוש לפי סכום.
"""
import io
from datetime import date, datetime, time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from homePage.models import Receipt, ReceiptCounter
from homePage.services.receipt_report import build_receipt_report, build_receipt_report_xlsx
from homePage.services.receipts import create_manual_receipt


def manual(amount="100", method="cash"):
    return create_manual_receipt(
        customer_name="דנה כהן", customer_email="dana@example.com",
        items=[{"description": "רכיבה", "amount": amount}], payment_method=method,
    )


def at(receipt, y, m, d, hh=12, mm=0):
    """קובע את תאריך ההנפקה (שעון ישראל) — created_at הוא auto_now_add."""
    dt = timezone.make_aware(datetime(y, m, d, hh, mm))
    Receipt.objects.filter(pk=receipt.pk).update(created_at=dt)
    receipt.refresh_from_db()
    return receipt


class ReceiptNumberingTest(TestCase):
    def test_numbers_are_consecutive(self):
        numbers = [manual().receipt_number for _ in range(3)]
        start = int(numbers[0][2:])
        self.assertEqual(numbers, [f"A-{n:06d}" for n in range(start, start + 3)])

    def test_failed_save_does_not_burn_a_number(self):
        first = manual()
        with patch.object(Receipt, "save", side_effect=IntegrityError("boom")):
            with self.assertRaises(IntegrityError):
                manual()
        second = manual()
        self.assertEqual(int(second.receipt_number[2:]), int(first.receipt_number[2:]) + 1)

    def test_counter_skips_a_number_that_is_already_taken(self):
        counter = ReceiptCounter.objects.get(pk=1)
        taken = f"A-{counter.last_number + 1:06d}"
        Receipt.objects.create(receipt_number=taken, customer_name="x", items=[], amount=Decimal("1"))
        new = manual()
        self.assertEqual(new.receipt_number, f"A-{counter.last_number + 2:06d}")


class ReceiptReportTest(TestCase):
    def setUp(self):
        self.a = at(manual("290", "credit"), 2026, 11, 3)
        self.b = at(manual("300", "cash"), 2026, 11, 15)
        self.c = at(manual("50", "cash"), 2026, 12, 1, 0, 30)    # 00:30 שעון ישראל — כבר דצמבר
        self.void = at(manual("1000", "bit"), 2026, 11, 20)
        Receipt.objects.filter(pk=self.void.pk).update(is_void=True)
        self.outside = at(manual("700"), 2026, 10, 31, 23, 50)   # אוקטובר — מחוץ לטווח

    def test_totals_counts_and_void_excluded(self):
        r = build_receipt_report(date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(r.valid_total, Decimal("590"))
        self.assertEqual(r.valid_count, 2)
        self.assertEqual(r.void_count, 1)
        self.assertEqual(r.void_total, Decimal("1000"))
        self.assertEqual(r.total_count, 3)

    def test_range_is_by_local_issue_date_and_inclusive(self):
        r = build_receipt_report(date(2026, 11, 1), date(2026, 12, 1))
        self.assertIn(self.c, r.receipts)
        self.assertNotIn(self.outside, r.receipts)
        self.assertEqual(len(r.by_month), 2)

    def test_by_payment_method_counts_only_valid(self):
        r = build_receipt_report(date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(dict((label, (n, s)) for label, n, s in r.by_method),
                         {"מזומן": (1, Decimal("300")), "אשראי": (1, Decimal("290"))})

    def test_full_sequence_has_no_missing_numbers(self):
        r = build_receipt_report(date(2026, 10, 1), date(2026, 12, 31))
        self.assertEqual(r.missing_numbers, [])

    def test_missing_number_is_reported(self):
        # מוחקים ישירות קבלה מאמצע הרצף (במערכת עצמה אי אפשר) — הדוח חייב להתריע
        number = self.b.receipt_number
        Receipt.objects.filter(pk=self.b.pk).delete()
        r = build_receipt_report(date(2026, 10, 1), date(2026, 12, 31))
        self.assertEqual(r.missing_numbers, [number])

    def test_excel_has_every_receipt_and_summary(self):
        from openpyxl import load_workbook

        r = build_receipt_report(date(2026, 11, 1), date(2026, 11, 30))
        wb = load_workbook(io.BytesIO(build_receipt_report_xlsx(r)))
        ws = wb["קבלות"]
        self.assertTrue(ws.sheet_view.rightToLeft)
        header = [c.value for c in ws[1]]
        status = header.index("סטטוס")
        self.assertNotIn("אמצעי תשלום", header)  # כבוי זמנית (EXCEL_INCLUDE_PAYMENT_METHOD)
        rows = list(ws.iter_rows(min_row=2, max_row=1 + r.total_count, values_only=True))
        self.assertEqual({row[0] for row in rows}, {self.a.receipt_number, self.b.receipt_number, self.void.receipt_number})
        row_290 = next(row for row in rows if row[3] == 290)
        self.assertEqual(row_290[1].date(), date(2026, 11, 3))
        self.assertEqual(row_290[status], "תקפה")
        self.assertIn("מבוטלת", [row[status] for row in rows])
        self.assertIn("סיכום", wb.sheetnames)


class ReceiptReportAdminTest(TestCase):
    def setUp(self):
        self.r290 = at(manual("290"), 2026, 11, 3)
        self.r300 = at(manual("300"), 2026, 11, 4)

    def _login_accountant(self):
        user = User.objects.create_user("acc", password="x", is_staff=True)
        user.groups.add(Group.objects.get(name="מנהלת חשבונות"))
        self.client.force_login(user)

    def test_accountant_can_open_report_and_download_excel(self):
        self._login_accountant()
        params = {"from": "2026-11-01", "to": "2026-11-30"}
        page = self.client.get(reverse("admin:homePage_receipt_report"), params)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "590.00")
        self.assertContains(page, "window.print()")

        xlsx = self.client.get(reverse("admin:homePage_receipt_report_excel"), params)
        self.assertEqual(xlsx.status_code, 200)
        self.assertIn("spreadsheetml", xlsx["Content-Type"])
        self.assertIn("attachment", xlsx["Content-Disposition"])

    def test_invalid_range_shows_error_without_report(self):
        self._login_accountant()
        page = self.client.get(reverse("admin:homePage_receipt_report"), {"from": "2026-12-01", "to": "2026-11-01"})
        self.assertContains(page, "תאריך ההתחלה מאוחר")
        self.assertNotContains(page, "window.print()")

    def test_receipt_list_links_to_report(self):
        self._login_accountant()
        resp = self.client.get(reverse("admin:homePage_receipt_changelist"))
        self.assertContains(resp, reverse("admin:homePage_receipt_report"))

    def test_search_by_amount(self):
        self._login_accountant()
        resp = self.client.get(reverse("admin:homePage_receipt_changelist"), {"q": "290"})
        self.assertContains(resp, self.r290.receipt_number)
        self.assertNotContains(resp, self.r300.receipt_number)
