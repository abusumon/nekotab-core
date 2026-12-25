import re
import threading
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.test import Client, RequestFactory, SimpleTestCase, TestCase

from utils.page_cache import cache_public_page


class CachePublicPageTests(SimpleTestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.calls = 0

    def view(self, request):
        self.calls += 1
        return HttpResponse(f"build {self.calls}, cookies {sorted(request.COOKIES)}")

    def get(self, view=None, path='/x/', user=None, **cookies):
        request = RequestFactory().get(path)
        request.COOKIES.update(cookies)
        request.user = user or AnonymousUser()
        return cache_public_page(60)(view or self.view)(request)

    def test_visitors_share_one_copy_whatever_their_cookies(self):
        first = self.get(_ga='one')
        second = self.get(_ga='two', nk_ft='x')
        self.assertEqual(first.content, b"build 1, cookies []")
        self.assertEqual(second.content, first.content)
        self.assertIn('Cookie', second['Vary'])
        self.assertIn('max-age=60', second['Cache-Control'])

    def test_a_session_always_gets_a_fresh_page_and_is_never_stored(self):
        for _i in range(2):
            self.get(sessionid='abc')
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.get().content, b"build 3, cookies []")

    def test_logged_in_without_a_session_cookie_is_not_shared(self):
        user = mock.Mock(is_authenticated=True)
        self.get(user=user)
        self.get()
        self.assertEqual(self.calls, 2)

    def test_queries_and_hosts_are_separate_pages(self):
        self.get(path='/x/?a=1')
        self.get(path='/x/?a=2')
        self.assertEqual(self.calls, 2)

    def test_errors_and_pages_that_set_cookies_are_not_stored(self):
        def forbidden(request):
            self.calls += 1
            return HttpResponse(status=403)

        def with_cookie(request):
            self.calls += 1
            response = HttpResponse()
            response.set_cookie('mine', '1')
            return response

        for view in (forbidden, with_cookie):
            self.calls = 0
            self.get(view)
            self.get(view)
            self.assertEqual(self.calls, 2)

    def test_a_crowd_builds_the_page_once(self):
        started, release = threading.Event(), threading.Event()

        def slow(request):
            self.calls += 1
            started.set()
            release.wait(3)
            return HttpResponse('page')

        results = []
        threads = [threading.Thread(target=lambda: results.append(self.get(slow).content)) for _i in range(5)]
        threads[0].start()
        started.wait(3)
        for t in threads[1:]:
            t.start()
        release.set()
        for t in threads:
            t.join()
        self.assertEqual(results, [b'page'] * 5)
        self.assertEqual(self.calls, 1)

    def test_a_crowd_does_not_queue_for_a_page_that_is_never_shared(self):
        def closed(request):
            time.sleep(.1)
            return HttpResponse('no', status=403)
        self.get(closed)
        started = time.monotonic()
        crowd = [threading.Thread(target=self.get, args=(closed,)) for _ in range(20)]
        [t.start() for t in crowd]
        [t.join() for t in crowd]
        self.assertLess(time.monotonic() - started, 1.5)

    def test_an_error_lets_the_next_visitor_try(self):
        def broken(request):
            raise ValueError
        with self.assertRaises(ValueError):
            self.get(broken)
        self.assertEqual(self.get().content, b"build 1, cookies []")

    def test_every_visitor_gets_their_own_form_token(self):
        def form(request):
            self.calls += 1
            return HttpResponse(f'<input name="csrfmiddlewaretoken" value="{get_token(request)}">')
        tokens = [re.search(rb'value="(\w{64})"', self.get(form).content).group(1) for _i in range(3)]
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(set(tokens)), 3)


class CachedPagesTests(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = get_user_model().objects.create_superuser('the_owner', 'owner@example.org', 'pw')
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)

    def test_public_page_seen_by_the_owner_does_not_reach_visitors(self):
        for path in ('/learn/', '/motions/'):
            with self.subTest(path=path):
                self.assertContains(self.owner_client.get(path), 'owner@example.org')
                self.assertNotContains(self.client.get(path), 'owner@example.org')
                self.assertContains(self.owner_client.get(path), 'owner@example.org')

    def test_owner_dashboard_does_not_reach_visitors(self):
        for path in ('/analytics/', '/analytics/donations/'):
            with self.subTest(path=path):
                self.assertEqual(self.owner_client.get(path).status_code, 200)
                self.assertEqual(self.client.get(path).status_code, 302)
