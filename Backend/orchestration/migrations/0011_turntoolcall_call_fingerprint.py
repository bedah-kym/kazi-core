from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orchestration', '0010_turntoolcall_effect'),
    ]

    operations = [
        migrations.AddField(
            model_name='turntoolcall',
            name='call_fingerprint',
            field=models.CharField(blank=True, db_default='', default='', max_length=32),
        ),
    ]
