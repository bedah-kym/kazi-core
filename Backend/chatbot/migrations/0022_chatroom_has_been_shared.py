from django.db import migrations, models
from django.db.models import Count, Q


def mark_shared_rooms(apps, schema_editor):
    rooms = apps.get_model("chatbot", "Chatroom").objects.using(schema_editor.connection.alias)
    for path in ("participants__User", "chats__member__User"):
        shared = rooms.annotate(
            people=Count(path, filter=~Q(**{f"{path}__username": "kazi"}), distinct=True),
        ).filter(people__gte=2)
        rooms.filter(pk__in=list(shared.values_list("pk", flat=True))).update(has_been_shared=True)


class Migration(migrations.Migration):
    dependencies = [("chatbot", "0021_reminder_status_missed")]

    operations = [
        migrations.AddField(
            model_name="chatroom",
            name="has_been_shared",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.RunPython(mark_shared_rooms, migrations.RunPython.noop),
    ]
