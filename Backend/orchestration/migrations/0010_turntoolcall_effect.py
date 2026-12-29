from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orchestration', '0009_receipt_indexes'),
    ]

    operations = [
        migrations.AddField(
            model_name='turntoolcall',
            name='effect',
            field=models.CharField(blank=True, db_default='', default='', max_length=10),
        ),
    ]
