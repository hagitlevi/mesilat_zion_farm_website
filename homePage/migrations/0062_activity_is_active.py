from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("homePage", "0061_receipt_booking"),
    ]

    operations = [
        migrations.AddField(
            model_name="activity",
            name="is_active",
            field=models.BooleanField(
                default=True,
                help_text="כיבוי מסתיר את הפעילות מהלקוחות באתר, בלי למחוק אותה ואת ההיסטוריה שלה.",
                verbose_name="פעילה?",
            ),
        ),
    ]
