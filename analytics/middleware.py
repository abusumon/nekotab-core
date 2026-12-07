import ipaddress
import hashlib
import json
import re
import threading
import time

from django.utils import timezone

from .models import PageView

REDIS_LIST_KEY = 'analytics:raw'
BUFFER_FLUSH_SIZE = 50    # trigger Celery flush when Redis queue reaches this length
REDIS_LIST_MAX = 10_000   # hard cap — LTRIM drops oldest entries beyond this
REDIS_SAMPLE_THRESHOLD = 8_000  # start reservoir sampling above this depth
REDIS_SAMPLE_RATE = 5     # keep 1 in N beacons under high load


class AnalyticsMiddleware:
    """Middleware to track page views and active sessions.

    PageView records are buffered in memory and flushed via bulk_create
    every BUFFER_SIZE inserts or FLUSH_INTERVAL seconds — whichever comes
    first.  This turns N individual INSERTs into a single multi-row INSERT,
    dramatically reducing DB round-trips under load.
    """

    BUFFER_SIZE = 50          # max records before forced flush
    FLUSH_INTERVAL = 10       # seconds between time-based flushes
    ACTIVE_SESSION_PING_TTL = 15  # seconds

    BOT_SIGNATURES = (
        'bot', 'spider', 'crawler', 'crawl', 'slurp', 'fetcher',
        'facebookexternalhit', 'whatsapp', 'telegrambot', 'discordbot',
        'bingpreview', 'headless', 'python-requests', 'httpclient',
        'uptime', 'healthcheck', 'monitor',
    )

    _active_ping: dict = {}
    _active_ping_lock = threading.Lock()
    
    # Paths to exclude from tracking.
    # NOTE: AJAX / JSON API paths are excluded separately via the
    # Accept-header check in track_request() below, so most /api/ paths
    # do not need to be listed here.  We only list known HTML-shell paths
    # that should NOT pollute user-visible page-view counts.
    EXCLUDED_PATTERNS = [
        r'^/static/',
        r'^/media/',
        r'^/jsi18n/',
        r'^/favicon',
        r'^/__debug__/',
        r'^/admin/jsi18n/',
        r'^/analytics/',
        r'^/database/',
        r'^/health',
        r'^/api/',
        r'/api/',          # any /t/<slug>/api/ sub-paths
        r'^/notifications/',
        r'^/campaigns/',
        r'^/unsubscribe/',
        r'^/ads\.txt',
        r'^/robots\.txt',
        r'^/sitemap',
        r'\.ico$',
        r'\.js$',
        r'\.css$',
        r'\.png$',
        r'\.jpg$',
        r'\.gif$',
        r'\.svg$',
        r'\.woff',
        r'\.ttf$',
        r'\.json$',
        r'\.xml$',
        r'\.txt$',
    ]
    
    def __init__(self, get_response):
        self.get_response = get_response
        self.excluded_re = [re.compile(p) for p in self.EXCLUDED_PATTERNS]
    
    @staticmethod
    def _is_html_request(request):
        """Return True only for browser requests that are navigating to an HTML page.

        Browsers send 'Accept: text/html,...' for full-page navigations.
        AJAX (fetch/XHR), JSON API calls, WebSocket upgrades, and other
        background requests do NOT include 'text/html' in the Accept header.
        Matching this is the most reliable way to mirror what Google Analytics
        counts as a "page view".
        """
        accept = request.META.get('HTTP_ACCEPT', '')
        # Must explicitly want HTML; empty Accept (curl-style) is excluded too.
        if 'text/html' not in accept:
            return False
        # Skip XHR/fetch even when Accept header leaks through (some frameworks
        # do send text/html in fetch calls).
        x_requested = request.META.get('HTTP_X_REQUESTED_WITH', '').lower()
        if x_requested == 'xmlhttprequest':
            return False
        # Skip turbo/htmx frame requests that aren't full navigations.
        if request.META.get('HTTP_TURBO_FRAME') or request.META.get('HTTP_HX_REQUEST'):
            return False
        return True

    def __call__(self, request):
        response = self.get_response(request)

        # Only count real browser page navigations (status 200).
        # Exclude AJAX, API, and background requests via the Accept-header
        # guard inside track_request(); 404s are intentionally excluded from
        # the public-facing page-view count so the number stays comparable
        # with what Google Analytics reports.
        if response.status_code == 200 and self._is_html_request(request) and not self._is_owner(request):
            self.track_request(request)

        return response

    #: How long an IP a site admin used stays out of the counts. Short, because
    #: mobile networks share one IP among many people.
    OWN_IP_SECONDS = 6 * 3600

    def _is_owner(self, request):
        """Site admins' own visits don't count: logged in as a superuser, or
        logged out on an IP a superuser used in the last few hours."""
        from django.core.cache import cache
        try:
            ip = self.get_client_ip(request)
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated and user.is_superuser:
                if ip:
                    cache.set(f'analytics:own_ip:{ip}', 1, self.OWN_IP_SECONDS)
                return True
            return bool(ip and cache.get(f'analytics:own_ip:{ip}'))
        except Exception:
            return False
    
    def should_track(self, path):
        """Check if this path should be tracked."""
        for pattern in self.excluded_re:
            if pattern.search(path):
                return False
        return True
    
    def get_client_ip(self, request):
        """Get the client's real IP address, or None if it isn't a valid IP."""
        xff = request.META.get('HTTP_X_FORWARDED_FOR')
        candidate = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR')
        try:
            return str(ipaddress.ip_address(candidate))
        except (ValueError, TypeError):
            return None
    
    def parse_user_agent(self, ua_string):
        """Simple user agent parsing."""
        ua = ua_string.lower()
        
        # Device type
        if ('mobile' in ua or 'android' in ua) and 'tablet' not in ua:
            device = 'Mobile'
        elif 'tablet' in ua or 'ipad' in ua:
            device = 'Tablet'
        else:
            device = 'Desktop'
        
        # Browser
        if 'firefox' in ua:
            browser = 'Firefox'
        elif 'edg' in ua:
            browser = 'Edge'
        elif 'chrome' in ua:
            browser = 'Chrome'
        elif 'safari' in ua:
            browser = 'Safari'
        elif 'opera' in ua or 'opr' in ua:
            browser = 'Opera'
        else:
            browser = 'Other'
        
        # OS
        if 'windows' in ua:
            os = 'Windows'
        elif 'mac os' in ua or 'macos' in ua:
            os = 'macOS'
        elif 'linux' in ua:
            os = 'Linux'
        elif 'android' in ua:
            os = 'Android'
        elif 'iphone' in ua or 'ipad' in ua:
            os = 'iOS'
        else:
            os = 'Other'
        
        return device, browser, os

    def is_probable_bot(self, ua_string):
        """Best-effort bot detection for human-centric analytics."""
        ua = (ua_string or '').lower()
        if not ua:
            return False
        return any(sig in ua for sig in self.BOT_SIGNATURES)

    def get_visitor_key(self, request, ip_address, user_agent, user):
        """Return a stable visitor key without forcing Django session creation."""
        if user and getattr(user, 'is_authenticated', False):
            return f'user:{user.pk}'

        existing_session = getattr(request.session, 'session_key', None)
        if existing_session:
            return f'sess:{existing_session}'

        # Anonymous fallback for clients that block cookies.
        source = f"{ip_address or '-'}|{(user_agent or '')[:160]}"
        digest = hashlib.sha256(source.encode('utf-8', errors='ignore')).hexdigest()[:32]
        return f'anon:{digest}'

    @classmethod
    def _should_touch_active_session(cls, session_key):
        """In-process throttle for ActiveSession writes."""
        now = time.monotonic()
        with cls._active_ping_lock:
            last = cls._active_ping.get(session_key)
            if last is not None and (now - last) < cls.ACTIVE_SESSION_PING_TTL:
                return False
            cls._active_ping[session_key] = now

            # Opportunistic cleanup to prevent unbounded memory growth.
            if len(cls._active_ping) > 5000:
                cutoff = now - (cls.ACTIVE_SESSION_PING_TTL * 2)
                cls._active_ping = {
                    key: ts for key, ts in cls._active_ping.items()
                    if ts >= cutoff
                }
            return True
    
    def track_request(self, request):
        """Track the page view and update active session."""
        path = request.path

        # When served via a tournament subdomain, the middleware rewrites
        # request.path to include a /<slug>/ prefix.  Strip it so that
        # analytics records the *real* URL the user sees.
        subdomain_slug = getattr(request, 'subdomain_tournament', None)
        if subdomain_slug:
            slug_prefix = f'/{subdomain_slug}/'
            display_path = '/' + path[len(slug_prefix):] if path.startswith(slug_prefix) else path
        else:
            display_path = path
        
        if not self.should_track(path):
            return
        
        try:
            ip_address = self.get_client_ip(request)
            user_agent = request.META.get('HTTP_USER_AGENT', '')
            referer = request.META.get('HTTP_REFERER', '')
            user = request.user if request.user.is_authenticated else None

            # Keep dashboard traffic metrics human-centric.
            if self.is_probable_bot(user_agent):
                return

            session_key = self.get_visitor_key(request, ip_address, user_agent, user)
            
            device, browser, os = self.parse_user_agent(user_agent)

            # Build the canonical full URL (subdomain-aware)
            if subdomain_slug:
                from django.conf import settings
                base_domain = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
                scheme = 'https' if request.is_secure() else 'http'
                full_url = f'{scheme}://{subdomain_slug}.{base_domain}{display_path}'
            else:
                full_url = request.build_absolute_uri()
            
            # Buffer the page view for bulk insertion
            pv = PageView(
                path=display_path,
                full_url=full_url,
                session_key=session_key,
                user=user,
                ip_address=ip_address,
                user_agent=user_agent[:500] if user_agent else '',
                referer=referer[:1000] if referer else '',
                device_type=device,
                browser=browser,
                os=os,
            )
            self._enqueue(pv)

            # Offload ActiveSession writes to Celery so the HTTP thread
            # never waits on a DB round-trip for analytics.
            if self._should_touch_active_session(session_key):
                from .tasks import touch_active_session
                touch_active_session.delay(
                    session_key=session_key,
                    user_id=user.pk if user else None,
                    ip_address=ip_address,
                    current_path=display_path,
                )
            
            # Periodically clean up stale sessions (1% of requests)
            import random
            if random.random() < 0.01:
                from .tasks import cleanup_stale_sessions
                cleanup_stale_sessions.delay()
                
        except Exception:
            # Don't break the site for analytics — but log so we can debug
            import logging
            logging.getLogger(__name__).warning('Analytics tracking failed', exc_info=True)

    # ------------------------------------------------------------------
    # Redis write-behind
    # ------------------------------------------------------------------

    @classmethod
    def _enqueue(cls, page_view):
        """Serialize a PageView to JSON and push it onto the Redis analytics queue.

        Applies reservoir sampling when the queue depth exceeds REDIS_SAMPLE_THRESHOLD
        (keep 1 in REDIS_SAMPLE_RATE beacons) and hard-caps the list at REDIS_LIST_MAX
        entries via LTRIM so a traffic spike cannot exhaust Redis memory.

        Triggers the Celery flush task once the queue reaches BUFFER_FLUSH_SIZE.
        """
        try:
            import random
            from django_redis import get_redis_connection
            r = get_redis_connection('default')

            queue_len = r.llen(REDIS_LIST_KEY)

            # Reservoir sampling: drop most beacons under high load
            if queue_len >= REDIS_SAMPLE_THRESHOLD and random.randint(1, REDIS_SAMPLE_RATE) != 1:
                return

            payload = json.dumps({
                'path': page_view.path,
                'full_url': page_view.full_url or '',
                'session_key': page_view.session_key or '',
                'user_id': page_view.user_id,
                'ip_address': page_view.ip_address,
                'user_agent': page_view.user_agent or '',
                'referer': page_view.referer or '',
                'device_type': page_view.device_type or '',
                'browser': page_view.browser or '',
                'os': page_view.os or '',
                'timestamp': timezone.now().isoformat(),
            })
            queue_len = r.rpush(REDIS_LIST_KEY, payload)

            # Hard cap: trim the list to REDIS_LIST_MAX, dropping oldest entries
            if queue_len > REDIS_LIST_MAX:
                r.ltrim(REDIS_LIST_KEY, -REDIS_LIST_MAX, -1)

            if queue_len >= BUFFER_FLUSH_SIZE:
                from .tasks import flush_analytics_buffer
                flush_analytics_buffer.delay()  # type: ignore[attr-defined]
        except Exception:
            import logging
            logging.getLogger(__name__).warning('Analytics enqueue to Redis failed', exc_info=True)
