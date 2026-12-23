"""Travel app unit tests"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from .models import (
    BookingReference,
    Event,
    Itinerary,
    ItineraryItem,
    SearchCache,
    TripFeedback,
)

User = get_user_model()


class ItineraryModelTests(TestCase):
    """Test Itinerary model"""

    def setUp(self):
        self.user = User.objects.create_user(username='testuser', email='test@example.com', password='pass123')  # nosec B106 — test fixture — fake credential

    def test_create_itinerary(self):
        """Test creating an itinerary"""
        itinerary = Itinerary.objects.create(
            user=self.user,
            title='Kenya Safari',
            region='kenya',
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=7),
            budget_ksh=150000.00
        )
        self.assertEqual(itinerary.title, 'Kenya Safari')
        self.assertEqual(itinerary.user, self.user)
        self.assertEqual(itinerary.status, 'draft')

    def test_itinerary_duration(self):
        """Test itinerary duration calculation"""
        start = timezone.now()
        end = start + timedelta(days=5)
        itinerary = Itinerary.objects.create(
            user=self.user,
            title='Test Trip',
            region='kenya',
            start_date=start,
            end_date=end
        )
        self.assertEqual(itinerary.duration_days, 6)  # 5 days + 1

    def test_itinerary_duration_missing_dates(self):
        """Duration should be 0 when dates are missing"""
        itinerary = Itinerary(user=self.user, title='No Dates', start_date=None, end_date=None)
        self.assertEqual(itinerary.duration_days, 0)

    def test_itinerary_str(self):
        """String repr includes title and username"""
        itinerary = Itinerary.objects.create(
            user=self.user,
            title='Short Getaway',
            region='kenya',
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=1)
        )
        self.assertIn('Short Getaway', str(itinerary))
        self.assertIn(self.user.username, str(itinerary))


class ItineraryItemModelTests(TestCase):
    """Test ItineraryItem model"""

    def setUp(self):
        self.user = User.objects.create_user(username='testuser', email='test@example.com', password='pass123')  # nosec B106 — test fixture — fake credential
        self.itinerary = Itinerary.objects.create(
            user=self.user,
            title='Test Trip',
            region='kenya',
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=7)
        )

    def test_create_itinerary_item(self):
        """Test creating an itinerary item"""
        item = ItineraryItem.objects.create(
            itinerary=self.itinerary,
            item_type='hotel',
            title='Safari Park Hotel',
            start_datetime=timezone.now(),
            provider='Booking.com',
            price_ksh=8500.00
        )
        self.assertEqual(item.title, 'Safari Park Hotel')
        self.assertEqual(item.item_type, 'hotel')
        self.assertEqual(item.status, 'planned')

    def test_item_ordering(self):
        """Test items ordered by sort_order and start_datetime"""
        time1 = timezone.now()
        time2 = time1 + timedelta(hours=1)

        item2 = ItineraryItem.objects.create(
            itinerary=self.itinerary,
            item_type='flight',
            title='Morning Flight',
            start_datetime=time2,
            sort_order=2
        )
        item1 = ItineraryItem.objects.create(
            itinerary=self.itinerary,
            item_type='bus',
            title='Bus Ride',
            start_datetime=time1,
            sort_order=1
        )

        items = ItineraryItem.objects.all()
        self.assertEqual(items[0].id, item1.id)
        self.assertEqual(items[1].id, item2.id)

    def test_item_str_and_default_status(self):
        """String repr and default status"""
        item = ItineraryItem.objects.create(
            itinerary=self.itinerary,
            item_type='event',
            title='City Festival',
            start_datetime=timezone.now(),
        )
        self.assertIn('City Festival', str(item))
        self.assertEqual(item.status, 'planned')


class EventModelTests(TestCase):
    """Test Event model"""

    def test_create_event(self):
        """Test creating an event"""
        event = Event.objects.create(
            title='Kenya Jazz Festival',
            category='music',
            start_datetime=timezone.now() + timedelta(days=10),
            location_name='Safari Park',
            location_country='Kenya',
            provider='Eventbrite',
            provider_id='evt_001'
        )
        self.assertEqual(event.title, 'Kenya Jazz Festival')
        self.assertEqual(event.category, 'music')

    def test_event_str(self):
        """String repr includes title and date"""
        event = Event.objects.create(
            title='Food Fair',
            category='food',
            start_datetime=timezone.now() + timedelta(days=3),
            location_name='Village Market',
            location_country='Kenya',
            provider='Eventbrite',
            provider_id='evt_002'
        )
        self.assertIn('Food Fair', str(event))


class SearchCacheModelTests(TestCase):
    """Test SearchCache model"""

    def test_create_cache_entry(self):
        """Test creating a cache entry"""
        import hashlib
        import json

        query = {'origin': 'Nairobi', 'destination': 'Mombasa'}
        query_hash = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()

        cache = SearchCache.objects.create(
            query_hash=query_hash,
            provider='buupass',
            query_json=query,
            result_json={'results': []},
            expires_at=timezone.now() + timedelta(hours=1)
        )
        self.assertEqual(cache.provider, 'buupass')
        self.assertFalse(cache.is_expired())
        self.assertEqual(cache.hit_count, 0)

    def test_cache_expiry(self):
        """Test cache expiry detection"""
        import hashlib
        import json

        query = {'test': 'query'}
        query_hash = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()

        cache = SearchCache.objects.create(
            query_hash=query_hash,
            provider='booking',
            query_json=query,
            result_json={},
            expires_at=timezone.now() - timedelta(hours=1)  # Already expired
        )
        self.assertTrue(cache.is_expired())

    def test_unique_cache_constraint(self):
        """Duplicate provider/query_hash should raise"""
        import hashlib
        import json

        query = {'origin': 'Nairobi', 'destination': 'Mombasa'}
        query_hash = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()
        SearchCache.objects.create(
            query_hash=query_hash,
            provider='amadeus',
            query_json=query,
            result_json={},
            expires_at=timezone.now() + timedelta(hours=1)
        )
        with self.assertRaises(IntegrityError):
            SearchCache.objects.create(
                query_hash=query_hash,
                provider='amadeus',
                query_json=query,
                result_json={},
                expires_at=timezone.now() + timedelta(hours=1)
            )


class BookingReferenceModelTests(TestCase):
    """Test BookingReference model"""

    def setUp(self):
        self.user = User.objects.create_user(username='booker', email='booker@example.com', password='pass123')  # nosec B106 — test fixture — fake credential
        self.itinerary = Itinerary.objects.create(
            user=self.user,
            title='Booking Trip',
            region='kenya',
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=2)
        )
        self.item = ItineraryItem.objects.create(
            itinerary=self.itinerary,
            item_type='hotel',
            title='Stay',
            start_datetime=timezone.now()
        )

    def test_booking_reference_str_prefers_reference(self):
        booking = BookingReference.objects.create(
            itinerary_item=self.item,
            provider='TestProvider',
            provider_booking_id='PROV123',
            booking_reference='REF999',
            confirmation_code='CONF1',
            booking_url='https://example.com/booking'
        )
        self.assertIn('REF999', str(booking))

    def test_booking_reference_str_fallback_provider_id(self):
        booking = BookingReference.objects.create(
            itinerary_item=self.item,
            provider='TestProvider',
            provider_booking_id='PROV123',
            booking_url='https://example.com/booking'
        )
        self.assertIn('PROV123', str(booking))


class TripFeedbackModelTests(TestCase):
    """Test TripFeedback model"""

    def test_feedback_defaults_and_str(self):
        user = User.objects.create_user(username='reviewer', email='rev@example.com', password='pass123')  # nosec B106 — test fixture — fake credential
        itinerary = Itinerary.objects.create(
            user=user,
            title='Review Trip',
            region='kenya',
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=1)
        )
        feedback = TripFeedback.objects.create(
            user=user,
            itinerary=itinerary,
            overall_rating=5,
            safety_rating=4,
            cost_rating=3,
            review_text='Nice trip.'
        )
        self.assertEqual(feedback.tags, [])
        self.assertIn('Review Trip', str(feedback))


class SavedTripTests(TestCase):
    """#422: a trip made by the removed trip builder is still there, whole, and only for its owner."""

    def setUp(self):
        self.user = User.objects.create_user(username='amina')
        self.other = User.objects.create_user(username='brian')
        start = timezone.make_aware(datetime(2026, 12, 27))
        self.trip = Itinerary.objects.create(
            user=self.user, title='Coast weekend', start_date=start, end_date=start + timedelta(days=3),
            metadata={'origin': 'Nairobi', 'destination': 'Mombasa'})
        self.saved = {'provider': 'Harbour', 'booking_url': 'https://example.com/room',
                      'ai_selected': True, 'ai_reasoning': 'Near the beach'}
        item = ItineraryItem.objects.create(
            itinerary=self.trip, item_type='hotel', title='Harbour House', start_datetime=start, status='booked',
            description='{"name": "Harbour House"}', price_ksh=Decimal('8500.50'), metadata=self.saved)
        BookingReference.objects.create(
            itinerary_item=item, provider='Harbour', provider_booking_id='H1', confirmation_code='CONF1',
            booking_url='https://example.com/room', status='confirmed')

    def test_the_owner_still_sees_the_whole_trip(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get('/travel/itineraries/'), 'Coast weekend')
        page = self.client.get(f'/travel/view/{self.trip.pk}/')
        for text in ('Coast weekend', 'Mombasa', 'Harbour House'):
            self.assertContains(page, text)
        [trip] = self.client.get('/travel/api/itinerary/').json()
        self.assertEqual(trip, self.client.get(f'/travel/api/itinerary/{self.trip.pk}/').json())
        self.assertEqual(trip['metadata'], {'origin': 'Nairobi', 'destination': 'Mombasa'})
        self.assertEqual(trip['items'], self.client.get(f'/travel/api/itinerary/{self.trip.pk}/items/').json())
        [item] = trip['items']
        self.assertEqual(
            [item[key] for key in ('title', 'description', 'status', 'price_ksh', 'metadata')],
            ['Harbour House', '{"name": "Harbour House"}', 'booked', '8500.50', self.saved])
        booking = ItineraryItem.objects.get(pk=item['id']).booking_reference
        self.assertEqual((booking.status, booking.confirmation_code), ('confirmed', 'CONF1'))

    def test_another_person_sees_none_of_it(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get('/travel/api/itinerary/').json(), [])
        self.assertNotContains(self.client.get('/travel/itineraries/'), 'Coast weekend')
        for path in ('view/{}/', 'api/itinerary/{}/', 'api/itinerary/{}/items/'):
            self.assertEqual(self.client.get('/travel/' + path.format(self.trip.pk)).status_code, 404, path)

    def test_the_address_of_the_empty_event_list_is_gone(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/travel/api/events/').status_code, 404)
