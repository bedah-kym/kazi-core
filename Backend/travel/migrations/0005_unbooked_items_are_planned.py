"""#422: ``book_travel_item`` marked an item booked and booked nothing. Those items are planned again."""
from django.db import migrations
from django.db.models import Q

NEVER_BOOKED = Q(booking_reference__status="pending") & (
    Q(booking_reference__confirmation_code__isnull=True) | Q(booking_reference__confirmation_code="")
)


def _change(apps, old, new):
    items = apps.get_model("travel", "ItineraryItem").objects
    ids = list(items.filter(NEVER_BOOKED, status=old).values_list("pk", flat=True))
    items.filter(pk__in=ids).update(status=new)


def to_planned(apps, schema_editor):
    _change(apps, "booked", "planned")


def to_booked(apps, schema_editor):
    _change(apps, "planned", "booked")


class Migration(migrations.Migration):

    dependencies = [
        ("travel", "0004_cache_provider_choices"),
    ]

    operations = [
        migrations.RunPython(to_planned, to_booked),
    ]
