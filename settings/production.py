from .core import *
import logging
from os import environ
from urllib.parse import urlparse

import dj_database_url
import sentry_sdk
from django.core.exceptions import ImproperlyConfigured
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.redis import RedisIntegration

from .core import TABBYCAT_VERSION

logger = logging.getLogger(__name__)

# ==============================================================================
# Production settings (self-hosted single-box deploy, e.g. Oracle Cloud A1)
# Activated by ON_PRODUCTION=1 in the container environment.
# PostgreSQL  → self-hosted in Docker on the box (no SSL required)
# Redis       → self-hosted in Docker on the box (no TLS required)
# HTTPS       → Terminated directly by nginx (Let's Encrypt), which proxies
#               HTTP to Django internally over the Docker network.
# ==============================================================================

if environ.get('TAB_DIRECTOR_EMAIL', ''):
    TAB_DIRECTOR_EMAIL = environ.get('TAB_DIRECTOR_EMAIL')

if environ.get('DJANGO_SECRET_KEY', ''):
    SECRET_KEY = environ.get('DJANGO_SECRET_KEY')

# Allow all *.nekotab.com subdomains and any extra hosts passed via
# ALLOWED_HOSTS (e.g., the box's raw IP during staging).
# Always allow localhost/127.0.0.1 so internal docker health checks keep
# working even when ALLOWED_HOSTS is explicitly set in .env.
_default_hosts = '.nekotab.com,localhost,127.0.0.1'
_configured_hosts = [
    host.strip() for host in environ.get('ALLOWED_HOSTS', _default_hosts).split(',') if host.strip()
]
for _internal_host in ('localhost', '127.0.0.1'):
    if _internal_host not in _configured_hosts:
        _configured_hosts.append(_internal_host)
ALLOWED_HOSTS = _configured_hosts

# nginx terminates TLS and proxies HTTP to Django over the internal Docker
# network. It sets X-Forwarded-Proto: https so Django knows the original
# request was HTTPS.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# Enforce HTTPS in production.
# Set DISABLE_HTTPS_REDIRECTS=disable for initial staging smoke-tests without TLS.
if environ.get('DISABLE_HTTPS_REDIRECTS', '') != 'disable':
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Exempt the internal health check path from the HTTPS redirect so that:
#  - docker-compose healthcheck (curl http://localhost:8000/health/) returns 200, not 301
#  - nginx's own /health/ probe works without TLS
SECURE_REDIRECT_EXEMPT = [r'^/health/$', r'^/ready/$']

# ==============================================================================
# Request limits
# Simple bulk-import forms (adjudicators/teams/etc.) submit one field group
# per row, so large imports can exceed Django's default field cap (1000).
# ==============================================================================
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

# ==============================================================================
# Postgres (self-hosted in Docker)
# ==============================================================================

# conn_max_age MUST stay 0 under UvicornWorker — see the outage of 2026-08-01,
# where every page on the site returned 500 for want of a database connection.
#
# Persistent connections assume a request-shaped lifecycle: open, serve, and be
# reaped at a known boundary. Channels has no such boundary. Every WebSocket
# consumer hop runs through database_sync_to_async, which calls
# close_old_connections() on the way in and out — but with a non-zero
# CONN_MAX_AGE that call *keeps* the connection rather than closing it, so the
# thread holds it for as long as the socket is open. The tournament screens hold
# their sockets open for the length of a round.
#
# Nothing then takes those connections back. gunicorn-prod.conf deliberately
# disables max_requests and timeout so that live sockets are never severed
# mid-round, which means workers are never recycled either. At 60 seconds, two
# workers accumulated all 100 of Postgres' connection slots in about 3.5 hours
# and the site died — including static-ish pages like /robots.txt, since the
# exhaustion is global rather than per-view.
#
# max_requests was hiding this leak by restarting the workers out from under it.
# Removing it (correctly — it was cutting off live tournaments) removed the
# accidental garbage collection along with it. The two settings are each right
# on their own and fatal together.
#
# Raising max_connections does not fix this; the leak is unbounded, so it only
# moves the outage a few hours out. Set DB_CONN_MAX_AGE only if this ever runs
# under a sync/WSGI worker, where persistent connections are safe again.
try:
    _db_conn_max_age = int(environ.get('DB_CONN_MAX_AGE', '0'))
except ValueError:
    _db_conn_max_age = 0

DATABASES = {
    'default': dj_database_url.config(
        default='postgres://nekotab:password@db:5432/nekotab',
        conn_max_age=_db_conn_max_age,
        # ssl_require=False: local Docker Postgres doesn't use SSL.
        # If you switch to a managed external DB, set DATABASE_URL with
        # ?sslmode=require and set ssl_require=True here.
        ssl_require=False,
    ),
}
# Kill any query running longer than 30 s. Prevents slow queries from
# exhausting the connection pool and taking the whole app down.
DATABASES['default']['OPTIONS'] = {
    'options': '-c statement_timeout=30000',  # 30 000 ms = 30 seconds
    'connect_timeout': 10,
}

# ==============================================================================
# Redis (self-hosted in Docker; also handles a managed rediss:// TLS URL
# with a self-signed cert, in case REDIS_URL ever points at a managed cache)
# ==============================================================================

_redis_url = environ.get('REDIS_URL', 'redis://localhost:6379')
_redis_scheme = (urlparse(_redis_url).scheme or '').lower()
_redis_uses_tls = _redis_scheme == 'rediss'

_redis_pool_kwargs = {}
if _redis_uses_tls:
    _redis_pool_kwargs['ssl_cert_reqs'] = None

_channels_host: dict = {
    'address': _redis_url,
}
if _redis_uses_tls:
    _channels_host['ssl_cert_reqs'] = None

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _redis_url,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 60,
            "CONNECTION_POOL_KWARGS": _redis_pool_kwargs,
        },
    },
}

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [_channels_host],
            # All of a worker's sockets share this queue; 100, the default, drops
            # messages when a round starts in many rooms at once.
            "capacity": 1500,
            # Remove channels from groups after 3 hours
            "group_expiry": 10800,
        },
    },
    # Live debate venues: each message is sent once per process and kept nowhere.
    "live": {
        "BACKEND": "channels_redis.pubsub.RedisPubSubChannelLayer",
        "CONFIG": {"hosts": [_channels_host], "prefix": "live"},
    },
}

# ==============================================================================
# Email
# Many cloud providers block outbound SMTP on 25/465/587.
# Prefer AWS SES over port 2587 (recommended) or a custom allowed relay port.
# Priority:
#   1) AWS_SES_SMTP_* (recommended)
#   2) generic EMAIL_* (legacy compatibility)
#   3) SENDGRID_API_KEY (legacy compatibility)
# ==============================================================================

def _env_int(name, default=None):
    raw = environ.get(name, default)
    if raw is None:
        raise ValueError(f"Environment variable {name} is required but not set.")
    if raw == "":
        raise ValueError(f"Environment variable {name} is set to an empty string.")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


_default_from = environ.get('DEFAULT_FROM_EMAIL', 'NekoTab Team <support@nekotab.com>')
DEFAULT_FROM_EMAIL = _default_from
SERVER_EMAIL = environ.get('SERVER_EMAIL', _default_from)
REPLY_TO_EMAIL = environ.get('REPLY_TO_EMAIL', DEFAULT_FROM_EMAIL)

# Participant/tournament mail only — private URLs, ballots, draws, motions.
# Restated here rather than left to core.py because everything else in this
# block is, and a reader scanning production email settings would otherwise
# conclude support@ is the only sender. Replies are unaffected: those go to
# each tournament's own director.
TOURNAMENT_FROM_EMAIL = environ.get('TOURNAMENT_FROM_EMAIL', 'tab-director@nekotab.com')
EMAIL_TIMEOUT = _env_int('EMAIL_TIMEOUT', 10)

_ses_smtp_user = (environ.get('AWS_SES_SMTP_USERNAME') or environ.get('SES_SMTP_USERNAME') or '').strip()
_ses_smtp_password = (environ.get('AWS_SES_SMTP_PASSWORD') or environ.get('SES_SMTP_PASSWORD') or '').strip()
_ses_smtp_host = (environ.get('AWS_SES_SMTP_HOST') or '').strip()

if _ses_smtp_user and _ses_smtp_password:
    EMAIL_HOST = _ses_smtp_host or environ.get('EMAIL_HOST', 'email-smtp.ap-southeast-2.amazonaws.com')
    EMAIL_HOST_USER = _ses_smtp_user
    EMAIL_HOST_PASSWORD = _ses_smtp_password
    EMAIL_PORT = _env_int('AWS_SES_SMTP_PORT', 2587)
    EMAIL_USE_TLS = environ.get('EMAIL_USE_TLS', 'true').lower() == 'true'
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'

elif (
    environ.get('EMAIL_HOST', '').strip()
    and environ.get('EMAIL_HOST_USER', '').strip()
    and environ.get('EMAIL_HOST_PASSWORD', '').strip()
):
    EMAIL_HOST = environ['EMAIL_HOST']
    EMAIL_HOST_USER = environ['EMAIL_HOST_USER']
    EMAIL_HOST_PASSWORD = environ['EMAIL_HOST_PASSWORD']
    EMAIL_PORT = _env_int('EMAIL_PORT', 2587)
    EMAIL_USE_TLS = environ.get('EMAIL_USE_TLS', 'true').lower() == 'true'
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'

elif environ.get('SENDGRID_API_KEY', '').strip():
    EMAIL_HOST = 'smtp.sendgrid.net'
    EMAIL_HOST_USER = 'apikey'
    EMAIL_HOST_PASSWORD = environ['SENDGRID_API_KEY']
    EMAIL_PORT = _env_int('EMAIL_PORT', 2525)
    EMAIL_USE_TLS = environ.get('EMAIL_USE_TLS', 'true').lower() == 'true'
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'

else:
    raise ImproperlyConfigured(
        "Production requires SMTP credentials. "
        "Set AWS_SES_SMTP_USERNAME/AWS_SES_SMTP_PASSWORD "
        "(recommended), or EMAIL_HOST/EMAIL_HOST_USER/EMAIL_HOST_PASSWORD."
    )

# ==============================================================================
# Subdomain routing
# ==============================================================================

SUBDOMAIN_BASE_DOMAIN = environ.get('SUBDOMAIN_BASE_DOMAIN', '').strip()
_subdomain_tournaments_requested = environ.get('SUBDOMAIN_TOURNAMENTS_ENABLED', 'true').lower() == 'true'
SUBDOMAIN_TOURNAMENTS_ENABLED = _subdomain_tournaments_requested and bool(SUBDOMAIN_BASE_DOMAIN)
if _subdomain_tournaments_requested and not SUBDOMAIN_BASE_DOMAIN:
    logger.warning(
        'SUBDOMAIN_TOURNAMENTS_ENABLED is true but SUBDOMAIN_BASE_DOMAIN is empty; '
        'subdomain routing is disabled.'
    )
RESERVED_SUBDOMAINS = environ.get('RESERVED_SUBDOMAINS', 'www,admin,api,jet,database,static,media').split(',')
ORGANIZATION_WORKSPACES_ENABLED = environ.get('ORGANIZATION_WORKSPACES_ENABLED', 'false').lower() == 'true'

# django_celery_beat must be in INSTALLED_APPS so its migrations create the
# periodic-task tables used by CELERY_BEAT_SCHEDULER = DatabaseScheduler.
INSTALLED_APPS = tuple(INSTALLED_APPS) + ('django_celery_beat',)

if SUBDOMAIN_BASE_DOMAIN:
    SESSION_COOKIE_DOMAIN = f".{SUBDOMAIN_BASE_DOMAIN}"
    SESSION_COOKIE_NAME = 'nekotab_sessionid'
    SESSION_COOKIE_SAMESITE = 'Lax'
    CSRF_COOKIE_DOMAIN = f".{SUBDOMAIN_BASE_DOMAIN}"
    CSRF_COOKIE_SAMESITE = 'Lax'
    csrf_trusted = [
        f"https://{SUBDOMAIN_BASE_DOMAIN}",
        f"https://*.{SUBDOMAIN_BASE_DOMAIN}",
    ]
    try:
        CSRF_TRUSTED_ORIGINS = list(set(globals().get('CSRF_TRUSTED_ORIGINS', []) + csrf_trusted))
    except Exception:
        CSRF_TRUSTED_ORIGINS = csrf_trusted

# ==============================================================================
# Sentry
# ==============================================================================

_sentry_dsn = environ.get('SENTRY_DSN')
if not environ.get('DISABLE_SENTRY') and _sentry_dsn:
    DISABLE_SENTRY = False
    sentry_sdk.init(
        dsn=_sentry_dsn,
        integrations=[
            DjangoIntegration(),
            LoggingIntegration(event_level=logging.WARNING),
            RedisIntegration(),
        ],
        send_default_pii=False,
        # Error reports say where, never what people wrote: bodies and variables hold passwords and messages.
        max_request_body_size='never',
        include_local_variables=False,
        release=TABBYCAT_VERSION,
    )
