import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from analytics.models import ActiveSession, PageView
from analytics.tasks import flush_analytics_buffer


class FakeRedis:
    """Just the list commands the flush uses."""

    def __init__(self, events):
        self.items = [json.dumps(e).encode() for e in events]

    def rpop(self, key, count):
        taken = self.items[-count:][::-1]
        del self.items[-count:]
        return taken or None

    def rpush(self, key, *values):
        self.items.extend(values)


def event(**kwargs):
    return {'path': '/', 'full_url': 'https://nekotab.com/', 'session_key': 'anon:1', 'user_id': None,
            'ip_address': '10.0.0.1', 'timestamp': '2026-12-25T10:00:00+00:00', **kwargs}


class FlushTests(TestCase):

    def flush(self, *events):
        self.redis = FakeRedis(events)
        with mock.patch('django_redis.get_redis_connection', return_value=self.redis):
            return flush_analytics_buffer()

    def test_batch_is_a_handful_of_queries(self):
        users = [get_user_model().objects.create_user(f'u{i}') for i in range(5)]
        events = [event(session_key=f'user:{u.pk}', user_id=u.pk) for u in users] * 10
        with self.assertNumQueries(4):  # users, two inserts, clean-up
            self.assertEqual(self.flush(*events), 50)
        self.assertEqual(PageView.objects.filter(user=users[0]).count(), 10)
        self.assertEqual(ActiveSession.objects.count(), 5)

    def test_active_session_follows_the_latest_page(self):
        self.flush(event(path='/new/', timestamp='2026-12-25T10:00:09+00:00'), event(path='/old/'))
        self.assertEqual(ActiveSession.objects.get().current_path, '/new/')
        started = ActiveSession.objects.get().started_at
        self.flush(event(path='/newer/', timestamp='2026-12-25T10:01:00+00:00'))
        session = ActiveSession.objects.get()
        self.assertEqual((session.current_path, session.started_at), ('/newer/', started))

    def test_deleted_user_bad_json_beacon_and_long_values(self):
        self.redis = FakeRedis([event(user_id=999999), event(path='/' + 'x' * 900, session_key='s' * 128),
                                event(session_key='beacon', source='beacon', org_slug='org')])
        self.redis.items.append(b'not json')
        with mock.patch('django_redis.get_redis_connection', return_value=self.redis):
            self.assertEqual(flush_analytics_buffer(), 3)
        self.assertEqual(PageView.objects.count(), 3)
        self.assertFalse(ActiveSession.objects.filter(session_key='beacon').exists())

    def test_characters_postgres_refuses_are_removed(self):
        self.flush(event(path='/a\x00b\ud800'))
        self.assertEqual(PageView.objects.get().path, '/ab?')

    def test_failed_insert_puts_events_back_in_order(self):
        events = [event(path='/a/'), event(path='/b/')]
        self.redis = FakeRedis(events)
        before = list(self.redis.items)
        with mock.patch('django_redis.get_redis_connection', return_value=self.redis), \
                mock.patch.object(PageView.objects, 'bulk_create', side_effect=RuntimeError), \
                self.assertRaises(Exception):
            flush_analytics_buffer()
        self.assertEqual(self.redis.items, before)

    def test_empty_queue_touches_nothing(self):
        with self.assertNumQueries(0):
            self.assertEqual(self.flush(), 0)
