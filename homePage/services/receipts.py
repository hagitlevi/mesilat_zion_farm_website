import logging
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string

from homePage.models import Receipt, ReceiptCounter

logger = logging.getLogger(__name__)


def _highest_existing_receipt_number() -> int:
  highest = 0
  for number in Receipt.objects.filter(receipt_number__startswith="A-").values_list("receipt_number", flat=True):
    m = re.fullmatch(r"A-(\d+)", number)
    if m:
      highest = max(highest, int(m.group(1)))
  return highest


def _assign_receipt_number(receipt: Receipt) -> None:
  """מקצה את המספר הבא מהמונה הייעודי (ReceiptCounter) ושומר את הקבלה — הכל בטרנזקציה אחת
  (סדרה A- משותפת לקבלות אוטומטיות וידניות כאחד).
  אם השמירה נכשלת, גם קידום המונה מתבטל — כך שקבלה שנכשלה באמצע לא "שורפת" מספר ואין חורים ברצף.
  select_for_update נועל את שורת המונה, כדי ששתי קבלות שנוצרות באותו רגע לא יקבלו אותו מספר."""
  with transaction.atomic():
    counter = ReceiptCounter.objects.select_for_update().filter(pk=1).first()
    if counter is None:
      # בדרך כלל השורה נוצרת במיגרציה 0064; זה רק גיבוי
      ReceiptCounter.objects.create(pk=1, last_number=_highest_existing_receipt_number())
      counter = ReceiptCounter.objects.select_for_update().get(pk=1)

    number = counter.last_number + 1
    # הגנה: אם המספר כבר תפוס (למשל קבלה שנוצרה ידנית), מדלגים קדימה — זה לא חור, המספר קיים
    while Receipt.objects.filter(receipt_number=f"A-{number:06d}").exists():
      number += 1

    receipt.receipt_number = f"A-{number:06d}"
    receipt.save()
    counter.last_number = number
    counter.save(update_fields=["last_number"])


def create_receipt_for_payment(payment, booking) -> Receipt:
  """יוצר קבלה דיגיטלית (snapshot) עבור תשלום שהצליח. לא נועד להיקרא יותר מפעם אחת לאותו payment."""
  activity_name = getattr(getattr(booking, "activity", None), "name", "") or ""
  customer_name = (getattr(payment, "customer_name", "") or getattr(booking, "customer_name", "") or "").strip()
  customer_email = (getattr(payment, "email", "") or getattr(booking, "customer_email", "") or "").strip().lower()
  amount = Decimal(getattr(payment, "amount_agorot", 0) or 0) / 100

  receipt = Receipt(
      payment=payment,
      booking=booking,
      customer_name=customer_name,
      customer_email=customer_email,
      items=[{"description": activity_name, "amount": str(amount)}],
      amount=amount,
      payment_method="credit",
  )
  _assign_receipt_number(receipt)
  return receipt


def create_manual_receipt(*, customer_name, customer_email, items, payment_method,
                           cheque_bank="", cheque_branch="", cheque_due_date="", created_by=None, standalone=False, booking=None) -> Receipt:
  """יוצר קבלה ידנית מהאדמין. `items` הוא רשימת dict-ים עם description/amount (טקסט/מחרוזת).
  זורק ValueError עם הודעה בעברית אם הקלט לא תקין."""
  cleaned_items = []
  total = Decimal("0")
  for item in items:
    description = (item.get("description") or "").strip()
    amount_raw = item.get("amount")
    if not description or amount_raw in (None, ""):
      continue
    try:
      amount = Decimal(str(amount_raw))
    except (InvalidOperation, ValueError):
      continue
    if amount <= 0:
      continue
    cleaned_items.append({"description": description, "amount": str(amount)})
    total += amount

  if not cleaned_items:
    raise ValueError("יש להזין לפחות פריט אחד עם תיאור וסכום תקין")

  if not (customer_name or "").strip():
    raise ValueError("יש להזין שם לקוח")

  if not (customer_email or "").strip():
    raise ValueError("יש להזין כתובת מייל")

  is_cheque = payment_method == "cheque"
  if is_cheque and not (cheque_bank.strip() and cheque_branch.strip() and cheque_due_date.strip()):
    raise ValueError("לתשלום בשיק יש למלא בנק, סניף וזמן פירעון")

  receipt = Receipt(
      customer_name=customer_name.strip(),
      customer_email=customer_email.strip(),
      items=cleaned_items,
      amount=total,
      payment_method=payment_method,
      cheque_bank=cheque_bank.strip() if is_cheque else "",
      cheque_branch=cheque_branch.strip() if is_cheque else "",
      cheque_due_date=cheque_due_date.strip() if is_cheque else "",
      created_by=created_by,
      standalone=standalone,
      booking=booking,
  )
  _assign_receipt_number(receipt)
  return receipt


def render_receipt_pdf(receipt: Receipt) -> bytes:
  """מרנדר את הקבלה כ-PDF. ה-import של weasyprint נמצא כאן (ולא בראש הקובץ) כי הוא תלוי בספריות
  מערכת (Pango/Cairo) שלא בהכרח מותקנות בסביבת פיתוח, ולא צריכות לחסום ייבוא/עבודה עם שאר האתר."""
  from weasyprint import HTML

  signature_path = finders.find("homePage/images/sign.png")
  signature_uri = Path(signature_path).as_uri() if signature_path else None

  logo_path = finders.find("homePage/images/logo.png")
  logo_uri = Path(logo_path).as_uri() if logo_path else None

  html_string = render_to_string(
      "homePage/receipt_pdf.html",
      {"receipt": receipt, "signature_uri": signature_uri, "logo_uri": logo_uri},
  )
  return HTML(string=html_string).write_pdf()


def render_receipts_pdf(receipts) -> bytes:
  """מרנדר כמה קבלות כ-PDF אחד, כל קבלה בעמוד נפרד (לשליחה נוחה לרואה חשבון בסוף חודש)."""
  from weasyprint import HTML

  signature_path = finders.find("homePage/images/sign.png")
  signature_uri = Path(signature_path).as_uri() if signature_path else None

  logo_path = finders.find("homePage/images/logo.png")
  logo_uri = Path(logo_path).as_uri() if logo_path else None

  html_string = render_to_string(
      "homePage/receipt_pdf_multi.html",
      {"receipts": receipts, "signature_uri": signature_uri, "logo_uri": logo_uri},
  )
  return HTML(string=html_string).write_pdf()


def send_manual_receipt_email(receipt: Receipt) -> bool:
  """שולח קבלה ידנית ללקוח במייל, עם ה-PDF מצורף. מחזיר True אם נשלח בפועל."""
  if not getattr(settings, "SEND_EMAIL", False):
    return False
  if not receipt.customer_email:
    return False

  subject = f"קבלה – חוות מסילת ציון · {receipt.receipt_number}"
  rlm = "‏"
  text_body = rlm + (
      f"שלום {receipt.customer_name},\n\n"
      f"מצורפת קבלה מספר {receipt.receipt_number} "
      f""
      f"\n\n"
      f""
      f"על סך ₪{receipt.amount}.\n\n"
      "זהו מייל אוטומטי – אין להשיב אליו."
  )

  html_body = f"""<!doctype html>
      <html lang="he" dir="rtl">
        <body style="margin:0;background:#f6f7f9;font-family:Arial,Helvetica,'Segoe UI',sans-serif;direction:rtl;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:24px 0;">
            <tr>
              <td align="center">
                <table role="presentation" width="500" cellpadding="0" cellspacing="0"
                       style="width:100%;max-width:500px;background:#ffffff;border-radius:12px;padding:24px;
                              direction:rtl;text-align:right;">
                  <tr><td style="font-size:15px;color:#222;line-height:1.7;">
                    <p style="margin:0 0 12px 0;">שלום {receipt.customer_name},</p>
                    <p style="margin:0 0 12px 0;">מצורפת קבלה מספר {receipt.receipt_number} על סך ₪{receipt.amount}.</p>
                    <p style="margin:16px 0 0 0;font-size:12.5px;color:#888;">זהו מייל אוטומטי – אין להשיב אליו.</p>
                  </td></tr>
                </table>
              </td>
            </tr>
          </table>
        </body>
      </html>
      """

  email = EmailMultiAlternatives(
      subject,
      text_body,
      getattr(settings, "DEFAULT_FROM_EMAIL", None),
      [receipt.customer_email],
  )
  email.attach_alternative(html_body, "text/html")

  try:
    pdf_bytes = render_receipt_pdf(receipt)
    email.attach(f"{receipt.receipt_number}.pdf", pdf_bytes, "application/pdf")
  except Exception:
    logger.exception("send_manual_receipt_email: PDF rendering failed for receipt %s", receipt.receipt_number)
    return False

  try:
    sent = email.send(fail_silently=False)
  except Exception:
    logger.exception("send_manual_receipt_email: send failed for receipt %s", receipt.receipt_number)
    return False
  return sent >= 1
