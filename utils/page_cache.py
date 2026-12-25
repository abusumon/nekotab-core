"""Page caching that can't hand one person's page to another.

Django's ``cache_page``, put on a view, never sees the ``Vary: Cookie`` header:
the session middleware adds it later. So a logged-in person's page (name, email,
even the owner's analytics) was stored and then served to every visitor for a
minute. Use these two instead:

* ``cache_public_page``: visitors without a session share one copy, drawn with
  no cookies at all. Anyone with a session always gets a fresh page, so a
  director sees a change straight after saving.
* ``cache_page_per_user``: for private pages, inside the permission check.
"""
import hashlib
import re
import time
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.middleware.csrf import _get_new_csrf_string, _unmask_cipher_token, get_token
from django.utils.cache import patch_response_headers, patch_vary_headers
from django.utils.translation import get_language
from django.views.decorators.cache import cache_page

# When a draw is released, hundreds of people ask for the same page in the same
# second. One request builds it; the rest wait this long for it, then build their own.
WAIT_SECONDS = 5
POLL_SECONDS = 0.1

_TOKEN_RE = re.compile(rb'(?<![A-Za-z0-9])[A-Za-z0-9]{64}(?![A-Za-z0-9])')
_COOKIE_KEYS = ('HTTP_COOKIE', 'CSRF_COOKIE', 'CSRF_COOKIE_NEEDS_UPDATE')


def _country(request):
    from utils.context_processors import _get_request_country_code
    return _get_request_country_code(request)  # printed in <html>, for the cookie banner


def _key(request, prefix):
    parts = (prefix, request.build_absolute_uri(), get_language() or '', _country(request))
    return 'public_page:' + hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def _render_without_cookies(view, request, args, kwargs):
    """The finished response, and where its form tokens were."""
    cookies = request.COOKIES
    kept = {k: request.META.pop(k) for k in _COOKIE_KEYS if k in request.META}
    secret = _get_new_csrf_string()
    request.COOKIES = {}
    request.META['CSRF_COOKIE'] = secret
    try:
        response = view(request, *args, **kwargs)
        if hasattr(response, 'render') and callable(response.render):
            response = response.render()
        rotated = request.META.get('CSRF_COOKIE') != secret
    finally:
        request.COOKIES = cookies
        for k in _COOKIE_KEYS:
            request.META.pop(k, None)
        request.META.update(kept)

    slot = b''
    if not response.streaming and not rotated:
        # Form tokens belong to one visitor: leave a gap, filled in on each visit.
        tokens = {t for t in _TOKEN_RE.findall(response.content) if _unmask_cipher_token(t.decode()) == secret}
        if tokens:
            slot = b'csrf-slot-' + secret.encode()
            body = response.content
            for token in tokens:
                body = body.replace(token, slot)
            response.content = body
    return response, slot, rotated


def _may_share(request, response, rotated):
    session = getattr(request, 'session', None)
    return (response.status_code == 200 and not response.streaming and not response.cookies and not rotated
            and 'private' not in response.get('Cache-Control', '')
            and 'no-store' not in response.get('Cache-Control', '')
            and (session is None or not session.modified))


def _finish(request, response, slot):
    if slot:
        response.content = response.content.replace(slot, get_token(request).encode())
    return response


def cache_public_page(timeout, key_prefix=''):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if (request.method not in ('GET', 'HEAD') or settings.SESSION_COOKIE_NAME in request.COOKIES
                    or 'HTTP_AUTHORIZATION' in request.META
                    or (hasattr(request, 'user') and request.user.is_authenticated)):
                return view(request, *args, **kwargs)

            key = _key(request, f'{key_prefix}:{request.method}')
            lock = key + ':building'
            deadline = time.monotonic() + WAIT_SECONDS
            while True:
                hit = cache.get(key)
                if hit is not None:
                    return _finish(request, *hit)
                if cache.get(key + ':own'):   # lately not a page to share (closed, redirected): don't queue for it
                    building = False
                    break
                building = cache.add(lock, 1, WAIT_SECONDS * 2)
                if building or time.monotonic() >= deadline:
                    break
                time.sleep(POLL_SECONDS)
            try:
                response, slot, rotated = _render_without_cookies(view, request, args, kwargs)
                if _may_share(request, response, rotated):
                    patch_response_headers(response, timeout)
                    patch_vary_headers(response, ('Accept-Language', 'Cookie'))
                    cache.set(key, (response, slot), timeout)
                elif building:
                    cache.set(key + ':own', 1, WAIT_SECONDS * 2)
            finally:
                if building:
                    cache.delete(lock)
            return _finish(request, response, slot)
        return wrapped
    return decorator


def cache_page_per_user(timeout):
    """Put on ``get`` (after the permission check), never on ``dispatch``."""
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            return cache_page(timeout, key_prefix=f'user-{request.user.pk}')(view)(request, *args, **kwargs)
        return wrapped
    return decorator
