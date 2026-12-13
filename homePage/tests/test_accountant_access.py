"""
משתמשת בקבוצת "מנהלת חשבונות": רואה ומסננת קבלות ומורידה PDF — ולא יכולה לשנות שום דבר
ולא להיכנס לשום מסך אחר באדמין (גם לא למסכים מותאמים שבודקים רק is_staff).
"""
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from homePage.models import Receipt


class AccountantAccessTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("accountant", password="x", is_staff=True)
        self.user.groups.add(Group.objects.get(name="מנהלת חשבונות"))
        self.client.force_login(self.user)
        self.receipt = Receipt.objects.create(
            receipt_number="A-999001", customer_name="דנה כהן", customer_email="dana@example.com",
            items=[{"description": "רכיבה", "amount": "300"}], amount=Decimal("300"), payment_method="cash",
        )

    # ─── מותר ───

    def test_can_list_and_filter_receipts(self):
        url = reverse("admin:homePage_receipt_changelist")
        self.assertContains(self.client.get(url), "A-999001")
        self.assertEqual(self.client.get(url, {"payment_method": "cash"}).status_code, 200)
        self.assertEqual(self.client.get(url, {"q": "דנה"}).status_code, 200)

    def test_receipt_page_is_view_only(self):
        resp = self.client.get(reverse("admin:homePage_receipt_change", args=[self.receipt.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'name="_save"')

    def test_only_browser_pdf_action_is_offered(self):
        resp = self.client.get(reverse("admin:homePage_receipt_changelist"))
        self.assertContains(resp, 'value="print_receipts"')
        self.assertNotContains(resp, 'value="download_pdf"')
        self.assertNotContains(resp, 'value="mark_void"')
        self.assertNotContains(resp, 'value="resend_receipt_email"')

    def test_admin_index_shows_only_receipts(self):
        resp = self.client.get(reverse("admin:index"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("admin:homePage_receipt_changelist"))
        self.assertNotContains(resp, reverse("admin:homePage_booking_changelist"))

    def test_can_open_print_page_for_selected_receipts(self):
        resp = self.client.post(reverse("admin:homePage_receipt_changelist"), {
            "action": "print_receipts", "_selected_action": [self.receipt.pk],
        })
        self.assertRedirects(resp, reverse("admin:homePage_receipt_print"), fetch_redirect_response=False)

        page = self.client.get(reverse("admin:homePage_receipt_print"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "A-999001")
        self.assertContains(page, "window.print()")
        self.assertContains(page, "<title>קבלה_A-999001</title>")

    def test_print_page_without_selection_goes_back_to_list(self):
        resp = self.client.get(reverse("admin:homePage_receipt_print"))
        self.assertRedirects(resp, reverse("admin:homePage_receipt_changelist"), fetch_redirect_response=False)

    # ─── חסום ───

    def test_cannot_edit_receipt(self):
        url = reverse("admin:homePage_receipt_change", args=[self.receipt.pk])
        resp = self.client.post(url, {"customer_email": "hacked@example.com", "_save": "1"})
        self.assertEqual(resp.status_code, 403)
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.customer_email, "dana@example.com")

    def test_cannot_void_receipt(self):
        resp = self.client.post(reverse("admin:homePage_receipt_changelist"), {
            "action": "mark_void", "_selected_action": [self.receipt.pk],
        })
        self.assertEqual(resp.status_code, 403)
        self.receipt.refresh_from_db()
        self.assertFalse(self.receipt.is_void)

    def test_pdf_download_is_blocked_for_now(self):
        url = reverse("admin:homePage_receipt_download", args=[self.receipt.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_cannot_issue_receipt(self):
        self.assertEqual(self.client.get(reverse("admin:homePage_receipt_create")).status_code, 403)

    def test_cannot_open_other_admin_screens(self):
        for name in (
            "admin:homePage_appointment_book",       # אשף הזמנה — בודק רק is_staff
            "admin:homePage_booking_changelist",
            "admin:homePage_payment_changelist",
            "admin:homePage_activity_changelist",
            "admin:homePage_monthlysummary_changelist",
            "admin:auth_user_changelist",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)


class RegularStaffUnaffectedTest(TestCase):
    def test_superuser_still_reaches_booking_wizard_and_receipt_actions(self):
        admin_user = User.objects.create_superuser("owner", password="x")
        self.client.force_login(admin_user)
        # Django מסתיר את תפריט הפעולות כשהרשימה ריקה — צריך לפחות קבלה אחת
        Receipt.objects.create(
            receipt_number="A-999002", customer_name="יוסי", items=[{"description": "x", "amount": "10"}],
            amount=Decimal("10"), payment_method="cash",
        )
        self.assertNotEqual(self.client.get(reverse("admin:homePage_appointment_book")).status_code, 403)
        resp = self.client.get(reverse("admin:homePage_receipt_changelist"))
        self.assertContains(resp, 'value="mark_void"')
        self.assertContains(resp, 'value="print_receipts"')
        self.assertNotContains(resp, 'value="download_pdf"')  # ההורדה הישנה (יצירת PDF בשרת) הוסרה
