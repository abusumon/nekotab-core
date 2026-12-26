import datetime
import os

from django.contrib.messages import constants as messages
from django.utils.translation import gettext_lazy as _


def _env_bool(name, default=False):
    """Parse a boolean environment variable.  Accepts 1/0, true/false, yes/no (case-insensitive)."""
    val = os.environ.get(name, '')
    if not val:
        return default
    return val.strip().lower() in ('1', 'true', 'yes')


BASE_DIR = os.path.dirname(os.path.abspath(os.path.join(__file__, os.pardir)))
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')
MEDIA_URL = '/media/'

# ==============================================================================
# Overwritten in environment-specific settings modules
# ==============================================================================

ADMINS = ('NekoTab', 'contact@nekotab.com'),
MANAGERS = ADMINS
DEBUG = _env_bool('DEBUG')
ENABLE_DEBUG_TOOLBAR = False # Must default to false; overriden in Dev config
DISABLE_SENTRY = True # Overriden in production config

# SECRET_KEY must be provided via environment variable in all environments.
# local.py generates a random key for development; production configs
# (production.py, render.py) read DJANGO_SECRET_KEY from the environment.
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', '')
if not SECRET_KEY and not os.environ.get('LOCAL_SETTINGS', ''):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY environment variable is required. "
        "Set it in your environment or use local.py for development."
    )

# Lemon Squeezy donations integration
LEMON_SQUEEZY_WEBHOOK_SECRET = os.environ.get('LEMON_SQUEEZY_WEBHOOK_SECRET', '')
LEMON_SQUEEZY_API_KEY = os.environ.get('LEMON_SQUEEZY_API_KEY', '')
LEMON_SQUEEZY_STORE_ID = os.environ.get('LEMON_SQUEEZY_STORE_ID', '')

# ==============================================================================
# Version
# ==============================================================================

NekoTab_VERSION = '2.10.0'
TABBYCAT_VERSION = '2.10.0'
NekoTab_CODENAME = 'Sphynx'
TABBYCAT_CODENAME = 'Sphynx'
READTHEDOCS_VERSION = 'v2.10.0'

# ==============================================================================
# Internationalization and Localization
# ==============================================================================

USE_I18N = True
USE_TZ = True
LANGUAGE_CODE = 'en'
TIME_ZONE = os.environ.get('TIME_ZONE', 'Australia/Melbourne')

LOCALE_PATHS = [
    os.path.join(BASE_DIR, 'locale'),
]

# Add custom languages not provided by Django
EXTRA_LANG_INFO = {
    'tzl': {
        # Use code for Talossan; can't use proper reserved code...
        # Talossan is a constructed language, without native speakers,
        # so the odds of having a translation are low.
        'code': 'tzl',
        'name': 'Translation',
        'name_local': 'Translation',
    },
}

# Languages that should be available in the switcher
import django.conf.locale
LANG_INFO = dict(django.conf.locale.LANG_INFO, **EXTRA_LANG_INFO)
django.conf.locale.LANG_INFO = LANG_INFO

LANGUAGES = [
    ('ar', _('Arabic')),
    ('ast', _('Asturian')),
    ('bn', _('Bengali')),
    ('bg', _('Bulgarian')),
    ('ca', _('Catalan')),
    ('cs', _('Czech')),
    ('de', _('German')),
    ('en', _('English')),
    ('es', _('Spanish')),
    ('fr', _('French')),
    ('he', _('Hebrew')),
    ('hi', _('Hindi')),
    ('id', _('Indonesian')),
    ('it', _('Italian')),
    ('ja', _('Japanese')),
    ('kk', _('Kazakh')),
    ('ms', _('Malay')),
    ('pt', _('Portuguese')),
    ('ro', _('Romanian')),
    ('ru', _('Russian')),
    ('tr', _('Turkish')),
    ('vi', _('Vietnamese')),
    ('zh-hans', _('Simplified Chinese')),
    ('tzl', _('Translation')),
]

STATICI18N_ROOT = os.path.join(BASE_DIR, "locale")

FORMAT_MODULE_PATH = [
    'utils.formats',
]

# ==============================================================================
# Django-specific Modules
# ==============================================================================

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Returns a clean 503 for DB statement timeouts; re-raises all other OperationalErrors.
    'tabbycat.middleware.db_timeout.QueryTimeoutMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # User language preferences; must be after Session
    'django.middleware.locale.LocaleMiddleware',
    # Set Etags; i.e. cached requests not on network; must precede Common
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.http.ConditionalGetMiddleware',
    'django.middleware.common.CommonMiddleware',
    # Must be after SessionMiddleware
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'axes.middleware.AxesMiddleware',
    # Rewrite subdomain requests to slug-based paths (feature gated)
    'utils.middleware.SubdomainTenantMiddleware',
    'utils.middleware.DebateMiddleware',
    # Paywalls the tab-director workspace of unpaid tournaments. Must follow
    # DebateMiddleware, which is what puts the tournament slug in scope.
    'donations.middleware.PremiumGateMiddleware',
    # 404 diagnostic logging
    'utils.middleware_404.Log404Middleware',
    # Redirect fallback: serves django.contrib.redirects entries
    'django.contrib.redirects.middleware.RedirectFallbackMiddleware',
    # Analytics tracking middleware
    'analytics.middleware.AnalyticsMiddleware',
]

TABBYCAT_APPS = (
    'core',
    'actionlog',
    'adjallocation',
    'adjfeedback',
    'analytics',
    'api',
    'availability',
    'breakqual',
    'campaigns',
    'donations',
    'checkins',
    'divisions', # obsolete
    'draw',
    'motions',
    'options',
    'organizations',
    'participants',
    'practice',
    'printing',
    'privateurls',
    'results',
    'retention',
    'tournaments',
    'venues',
    'utils',
    'users',
    'standings',
    'notifications',
    'importer',
    'analyzer',
    'registration',
    'forum',
    'motionbank',
    'content',
    'participant_crm',
    'chat',
    'prereg',
    'tickets',
    'support',
)

# Optional private add-ons that live outside this repository. Each is loaded
# only when importable, so this codebase runs without them.
import importlib.util  # noqa: E402

for _optional_app in ('agent_api', 'portal', 'arena', 'hq'):
    if importlib.util.find_spec(_optional_app) is not None:
        TABBYCAT_APPS += (_optional_app,)

INSTALLED_APPS = (
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',
    'daphne',
    'jet',
    'utils.admin_site.NekoTabAdminConfig',  # custom admin site (replaces 'django.contrib.admin')
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.sitemaps',
    'django.contrib.sites',
    'django.contrib.redirects',
    'axes',
    'channels', # For Websockets / real-time connections (above whitenoise)
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'django_summernote',  # Keep above our apps; as we unregister an admin model
    'django.contrib.messages') \
    + TABBYCAT_APPS + (
    'dynamic_preferences',
    'django_extensions',  # For Secret Generation Command
    'gfklookupwidget',
    'formtools',
    'statici18n', # Compile js translations as static file; saving requests
    'polymorphic',
    'corsheaders',
    'rest_framework',
    'rest_framework.authtoken',
    'rest_framework_simplejwt',
    'drf_spectacular',
    'django_better_admin_arrayfield',
)

ROOT_URLCONF = 'urls'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/'
FIXTURE_DIRS = (os.path.join(os.path.dirname(BASE_DIR), 'data', 'fixtures'), )
SILENCED_SYSTEM_CHECKS = ('urls.W002',)

# ==============================================================================
# Templates
# ==============================================================================

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'OPTIONS': {
            'context_processors': [
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.debug',
                'django.template.context_processors.i18n',
                'django.template.context_processors.media',
                'django.template.context_processors.static',
                'django.template.context_processors.tz',
                'django.template.context_processors.request',  # for Jet
                'utils.context_processors.debate_context',  # for tournament config vars
                'dynamic_preferences.processors.global_preferences',
            ] + (['portal.context_processors.public_nav', 'portal.context_processors.tracking']
                 if 'portal' in TABBYCAT_APPS else []) + (
                ['arena.context_processors.server_nav'] if 'arena' in TABBYCAT_APPS else []) + (
                ['hq.context.hq'] if 'hq' in TABBYCAT_APPS else []),
            'loaders': [
                ('django.template.loaders.cached.Loader', [
                    'django.template.loaders.filesystem.Loader',
                    'django.template.loaders.app_directories.Loader',
                ]),
            ],
        }
    },
]

# ==============================================================================
# Caching
# ==============================================================================

PUBLIC_FAST_CACHE_TIMEOUT = int(os.environ.get('PUBLIC_FAST_CACHE_TIMEOUT', 60 * 1))
PUBLIC_SLOW_CACHE_TIMEOUT = int(os.environ.get('PUBLIC_SLOW_CACHE_TIMEOUT', 60 * 3.5))
TAB_PAGES_CACHE_TIMEOUT = int(os.environ.get('TAB_PAGES_CACHE_TIMEOUT', 60 * 120))

# Default cache backend is local memory.
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    },
}

# Use cached_db so authentication sessions survive cache misses/outages.
# This preserves cache speed while keeping the DB as a durable fallback.
SESSION_ENGINE = 'django.contrib.sessions.backends.cached_db'

# ==============================================================================
# Static Files and Compilation
# ==============================================================================

STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATIC_URL = '/static/'

STATICFILES_DIRS = (
    os.path.join(BASE_DIR, 'static'),
    os.path.join(BASE_DIR, 'locale'),  # django-statici18n jsi18n compiled JS
)

STATICFILES_FINDERS = (
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
)

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

# Ensure uploaded files are readable by the web server.
FILE_UPLOAD_PERMISSIONS = 0o644

# ── DigitalOcean Spaces (primary cloud storage) ──────────────────────────────
# Set DO_SPACES_KEY + DO_SPACES_SECRET + DO_SPACES_BUCKET in env.
# Optionally set DO_SPACES_REGION (default: sgp1) and DO_SPACES_CDN_ENDPOINT.
#
# Example .env:
#   DO_SPACES_KEY=your_access_key
#   DO_SPACES_SECRET=your_secret_key
#   DO_SPACES_BUCKET=nekotab
#   DO_SPACES_REGION=sgp1
#   DO_SPACES_CDN_ENDPOINT=https://nekotab.sgp1.cdn.digitaloceanspaces.com
if os.environ.get('DO_SPACES_KEY'):
    _do_region = os.environ.get('DO_SPACES_REGION', 'sgp1')
    _do_bucket = os.environ.get('DO_SPACES_BUCKET', 'nekotab')
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
    }
    AWS_ACCESS_KEY_ID       = os.environ['DO_SPACES_KEY']
    AWS_SECRET_ACCESS_KEY   = os.environ['DO_SPACES_SECRET']
    AWS_STORAGE_BUCKET_NAME = _do_bucket
    AWS_S3_ENDPOINT_URL     = f"https://{_do_region}.digitaloceanspaces.com"
    # CDN endpoint — if a custom CDN domain is set, use it; otherwise fall back
    # to the direct Spaces URL so cdn_url is always an absolute HTTPS URL.
    # No CDN custom domain — org media is served through Django's
    # /api/v1/orgs/<slug>/media/<id>/serve/ endpoint which enforces org
    # membership before generating a short-lived boto3 presigned URL.
    # AWS_QUERYSTRING_AUTH defaults to True in django-storages (presigned URLs
    # required for private files). Do NOT set it to False here.
    AWS_S3_CUSTOM_DOMAIN    = ''
    AWS_DEFAULT_ACL         = None  # private; no public ACL
    AWS_S3_OBJECT_PARAMETERS = {'CacheControl': 'max-age=86400'}
    AWS_LOCATION            = 'media'
    MEDIA_URL               = '/media/'  # org media accessed via serve endpoint

# ── Cloudinary fallback (legacy / Heroku) ────────────────────────────────────
# Only used when DO Spaces is NOT configured. Set CLOUDINARY_URL=cloudinary://...
elif os.environ.get('CLOUDINARY_URL'):
    INSTALLED_APPS = tuple(list(INSTALLED_APPS) + ['cloudinary_storage', 'cloudinary'])
    STORAGES["default"] = {
        "BACKEND": "cloudinary_storage.storage.MediaCloudinaryStorage",
    }

# ==============================================================================
# Logging
# ==============================================================================

MESSAGE_STORAGE = 'django.contrib.messages.storage.session.SessionStorage'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
        },
        'sentry.errors': {
            'level': 'INFO',
            'handlers': ['console'],
            'propagate': False,
        },
    },
    'formatters': {
        'standard': {
            'format': '[%(asctime)s] %(levelname)s %(name)s: %(message)s',
        },
    },
}

for app in TABBYCAT_APPS:
    LOGGING['loggers'][app] = {
        'handlers': ['console'],
        'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
    }

# 404 diagnostic logger — routes to console output.
LOGGING['loggers']['nekotab.404'] = {
    'handlers': ['console'],
    'level': 'WARNING',
    'propagate': False,
}

# Required by django.contrib.redirects and django.contrib.sites
try:
    SITE_ID = int(os.environ.get('SITE_ID', '1'))
except ValueError:
    SITE_ID = 1

# ==============================================================================
# Messages
# ==============================================================================

MESSAGE_TAGS = {messages.ERROR: 'danger', }

# ==============================================================================
# Summernote (WYSWIG)
# ==============================================================================

SUMMERNOTE_THEME = 'bs4' # Bootstrap 4

SUMMERNOTE_CONFIG = {
    'width': '100%',
    'height': '480',
    'toolbar': [
        ['style', ['bold', 'italic', 'underline', 'fontsize', 'color', 'clear']],
        ['para', ['ul', 'ol']],
        ['insert', ['link', 'picture']],
        ['misc', ['undo', 'redo', 'codeview']],
    ],
    'disable_upload': True,
    'iframe': True, # Necessary; if just to compartmentalise jQuery dependency,
}

X_FRAME_OPTIONS = 'SAMEORIGIN' # Necessary to get Django-Summernote working because of Django 3 changes

# ==============================================================================
# Database
# ==============================================================================

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
    },
}

# Silently reconnect persistent connections that have gone stale (e.g. after
# a Postgres restart) rather than raising an error on the first request.
CONN_HEALTH_CHECKS = True

DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# ==============================================================================
# Channels
# ==============================================================================

ASGI_APPLICATION = "asgi.application"

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    },
}

# ==============================================================================
# Dynamic preferences
# ==============================================================================

DYNAMIC_PREFERENCES = {
    'REGISTRY_MODULE': 'preferences',
}

# ==============================================================================
# REST Framework
# ==============================================================================

REST_FRAMEWORK = {
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': os.environ.get('API_THROTTLE_ANON', '60/minute'),
        'user': os.environ.get('API_THROTTLE_USER', '300/minute'),
    },
    'DEFAULT_PAGINATION_CLASS': 'drf_link_header_pagination.LinkHeaderLimitOffsetPagination',
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'TEST_REQUEST_DEFAULT_FORMAT': 'json',
    'TEST_REQUEST_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'NekoTab API',
    'DESCRIPTION': 'Parliamentary debate tabulation software',
    'VERSION': '1.3.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'SCHEMA_PATH_PREFIX': r'api/v\d+',
    'CONTACT': {'name': 'NekoTab', 'email': 'contact@nekotab.com'},
    'LICENSE': {'name': 'AGPL 3', 'url': 'https://www.gnu.org/licenses/agpl-3.0.en.html'},
    'EXTENSIONS_INFO': {
        "x-logo": {
            "url": "/static/logo.svg",
            "altText": "NekoTab logo",
        },
    }
}

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': datetime.timedelta(minutes=15),
    'REFRESH_TOKEN_LIFETIME': datetime.timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# ----------------------------------------
# CORS-related settings for REST framework
# ----------------------------------------

CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = [
    o.strip() for o in
    os.environ.get('CORS_ALLOWED_ORIGINS', 'https://nekotab.com,https://www.nekotab.com').split(',')
    if o.strip()
]
CORS_URLS_REGEX = r'^/api(/.*)?$'

# ==============================================================================
# Celery
# ==============================================================================

CELERY_BROKER_URL = os.environ.get('REDIS_URL', 'redis://localhost:6379/1')
CELERY_RESULT_BACKEND = os.environ.get('REDIS_URL', 'redis://localhost:6379/1')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'UTC'
# Nothing reads task results, and each one cost two Redis writes and a day's storage.
CELERY_TASK_IGNORE_RESULT = True
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'
# Beat wakes for every due job anyway. Its default is to also ask the database
# every 5 s whether the timetable was edited.
CELERY_BEAT_MAX_LOOP_INTERVAL = 60

# ---------------------------------------------------------------------------
# Celery queues — separate workers can consume individual queues to isolate
# analytics throughput from user-facing email/media tasks.
#
# Start workers:
#   celery -A tabbycat.celery worker -Q analytics --concurrency=2
#   celery -A tabbycat.celery worker -Q media     --concurrency=2
#   celery -A tabbycat.celery worker -Q email     --concurrency=4
#   celery -A tabbycat.celery worker -Q lifecycle --concurrency=1
#   celery -A tabbycat.celery worker -Q default   --concurrency=4
# ---------------------------------------------------------------------------
from kombu import Queue  # noqa: E402

CELERY_TASK_QUEUES = (
    Queue('default'),
    Queue('analytics'),
    Queue('media'),
    Queue('notifications'),  # renamed from 'email' — covers email + push notifications
    Queue('lifecycle'),
)
CELERY_TASK_DEFAULT_QUEUE = 'default'

CELERY_TASK_ROUTES = {
    # Analytics pipeline
    'analytics.tasks.flush_analytics_buffer':         {'queue': 'analytics'},
    'analytics.tasks.aggregate_analytics_hourly':     {'queue': 'analytics'},
    'analytics.tasks.populate_daily_stats':           {'queue': 'analytics'},
    # Media processing (thumbnail generation, S3 upload)
    'organizations.tasks.process_media_asset':        {'queue': 'media'},
    # Lifecycle (heavy, runs infrequently — isolated to avoid blocking others)
    # Cascade-deletes whole tournaments; belongs with the other heavy,
    # infrequent work rather than in front of anything latency-sensitive.
    'tournaments.tasks.cleanup_expired_demos':         {'queue': 'lifecycle'},
    # Notifications (email delivery, push) — high-priority, separate from analytics
    'notifications.*':                                {'queue': 'notifications'},
    # A big round is hundreds of emails: they wait here, not in front of sign-in and payment mail.
    'arena.tasks.send_invites':                       {'queue': 'default'},
    'arena.tasks.*':                                  {'queue': 'notifications'},
    'donations.tasks.send_payment_reminders':          {'queue': 'notifications'},
    'donations.tasks.send_premium_gifts':              {'queue': 'notifications'},
    # Default queue catches everything else
}

# Periodic tasks — analytics pipeline
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    # Drain the Redis analytics queue every 30 s so events reach the DB promptly
    'flush-analytics-buffer': {
        'task': 'analytics.tasks.flush_analytics_buffer',
        'schedule': 30.0,
        # The next one is due by then: don't let them pile up behind a slow job.
        'options': {'queue': 'analytics', 'expire_seconds': 25},
    },
    # Hourly per-org aggregation — keeps the analytics dashboard fresh without
    # waiting until midnight. Runs at the top of every hour.
    'aggregate-analytics-hourly': {
        'task': 'analytics.tasks.aggregate_analytics_hourly',
        'schedule': crontab(minute=0),
        'options': {'queue': 'analytics'},
    },
    # Full-day reconciliation pass at 00:05 UTC — keeps DailyStats consistent.
    # Do NOT remove; this is the authoritative daily roll-up.
    'populate-daily-stats': {
        'task': 'analytics.tasks.populate_daily_stats',
        'schedule': crontab(hour=0, minute=5),
        'kwargs': {'days': 1},
        'options': {'queue': 'analytics'},
    },
    # Reap expired demo tournaments. Every 15 minutes, so a demo outlives its
    # nominal DEMO_TOURNAMENT_LIFETIME_HOURS by at most a quarter of an hour —
    # close enough that the banner does not lie, and infrequent enough that the
    # cascade deletes never queue up behind each other.
    'cleanup-expired-demos': {
        'task': 'tournaments.tasks.cleanup_expired_demos',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'lifecycle'},
    },
    # Remind directors who created a tournament but haven't paid. The command
    # targets a 2-3 hour-old window, so a 15-minute tick means no tournament
    # sits in that window for more than 15 minutes before being considered —
    # same tolerance as cleanup-expired-demos above.
    'send-payment-reminders': {
        'task': 'donations.tasks.send_payment_reminders',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'notifications'},
    },
    # 'send-premium-gifts' (buy one, get one free) was switched off on
    # 2026-11-18. The task still exists; add the entry back to restart it.
}

if 'portal' in TABBYCAT_APPS:
    MIDDLEWARE.append('portal.announcement.AnnouncementMiddleware')

# NekoTab Server, the online debate rooms (private app). Calls go through a LiveKit server; without
# these three the rooms still work, with no sound or picture. ARENA_PUBLIC opens
# it to every tab director; until then only superusers can set one up.
LIVEKIT_URL = os.environ.get('LIVEKIT_URL', '')            # wss://nekotab.com
LIVEKIT_API_KEY = os.environ.get('LIVEKIT_API_KEY', '')
LIVEKIT_API_SECRET = os.environ.get('LIVEKIT_API_SECRET', '')
LIVEKIT_API_URL = os.environ.get('LIVEKIT_API_URL', '')    # the same server from inside: http://livekit:7880
ARENA_PUBLIC = os.environ.get('ARENA_PUBLIC', '0').lower() in ('1', 'true', 'yes')
# Busy venues up to which every camera, and then the speaker's alone, may be on: "6,16".
if os.environ.get('ARENA_CAMERAS'):
    ARENA_CAMERAS = dict(zip(('all', 'speaker'), map(int, os.environ['ARENA_CAMERAS'].split(','))))

# NekoTab's nightly owner report at 23:00 Bangladesh time (17:00 UTC; beat runs
# in UTC). Only when the private portal app is installed.
if 'portal' in TABBYCAT_APPS:
    CELERY_BEAT_SCHEDULE['portal-daily-digest'] = {
        'task': 'portal.tasks.send_daily_digest',
        'schedule': crontab(hour=17, minute=0),
        'options': {'queue': 'notifications'},
    }
    # Weekly Debate: closes Thursday 21:00 Dhaka, tallies, opens the next motion.
    CELERY_BEAT_SCHEDULE['portal-weekly-tick'] = {
        'task': 'portal.tasks.weekly_tick',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'notifications'},
    }
    # A tournament still under 2 teams a day after creation: one reminder email.
    CELERY_BEAT_SCHEDULE['portal-team-nudges'] = {
        'task': 'portal.tasks.send_team_nudges',
        'schedule': crontab(minute=20),
        'options': {'queue': 'notifications'},
    }
if 'arena' in TABBYCAT_APPS:
    # NekoTab Server: a released draw becomes venues, and invitations go out.
    CELERY_BEAT_SCHEDULE['arena-follow-tabs'] = {
        'task': 'arena.tasks.follow_tabs',
        'schedule': 60.0,
        'options': {'queue': 'notifications', 'expire_seconds': 50},
    }

# ==============================================================================
# Encryption
# ==============================================================================

# Fernet key for symmetric encryption of stored secrets (SMTP passwords, etc.)
# Generate with: from cryptography.fernet import Fernet; Fernet.generate_key()
FERNET_KEY = os.environ.get('FERNET_KEY', '')

# ==============================================================================
# Security headers
# ==============================================================================

SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', 31536000))
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'

# ==============================================================================
# Password validators
# ==============================================================================

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Authentication backends
# The TournamentAdminBackend grants admin model permissions to tournament
# owners and org OWNER/ADMIN users so they can use the /database/ editor.
AUTHENTICATION_BACKENDS = [
    'axes.backends.AxesStandaloneBackend',
    'utils.admin_site.TournamentAdminBackend',
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'SCOPE': ['profile', 'email'],
        'AUTH_PARAMS': {'access_type': 'online'},
    }
}

_google_client_id = os.environ.get('GOOGLE_OAUTH_CLIENT_ID') or os.environ.get('GOOGLE_CLIENT_ID', '')
_google_client_secret = os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET') or os.environ.get('GOOGLE_CLIENT_SECRET', '')
if _google_client_id and _google_client_secret:
    SOCIALACCOUNT_PROVIDERS['google']['APP'] = {
        'client_id': _google_client_id,
        'secret': _google_client_secret,
        'key': '',
    }

# django-allauth configuration
ACCOUNT_ADAPTER = 'users.adapter.NekotabAccountAdapter'
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = True
ACCOUNT_LOGIN_METHODS = {'email', 'username'}
ACCOUNT_SIGNUP_FIELDS = ['email*', 'username*', 'password1*', 'password2*']
ACCOUNT_EMAIL_VERIFICATION = 'none'  # We handle verification in users.views
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_LOGIN_ON_GET = True

# Google OAuth → existing account auto-connection
# Google verifies emails before issuing OAuth tokens, so trusting Google's
# email for account matching is safe. These settings allow a Google login to
# automatically connect to an existing NekoTab account with the same email
# instead of showing the social-account signup form.
SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True
SOCIALACCOUNT_AUTO_CONNECT_BY_EMAIL = True

# ==============================================================================
# Subdomain routing (defaults; can be overridden in env-specific settings)
# ==============================================================================

# Disabled by default; enable in environment settings (e.g., production.py)
SUBDOMAIN_TOURNAMENTS_ENABLED = _env_bool('SUBDOMAIN_TOURNAMENTS_ENABLED')
SUBDOMAIN_BASE_DOMAIN = os.environ.get('SUBDOMAIN_BASE_DOMAIN', '')
RESERVED_SUBDOMAINS = os.environ.get(
    'RESERVED_SUBDOMAINS', 'www,admin,api,jet,database,static,media'
).split(',')

# Organization workspace routing; when False, SubdomainTenantMiddleware
# behaves identically to the old SubdomainTournamentMiddleware.
ORGANIZATION_WORKSPACES_ENABLED = _env_bool('ORGANIZATION_WORKSPACES_ENABLED')

# Cross-subdomain session/CSRF cookies: when a base domain is configured,
# set the cookie domain to the parent domain so that a session created at
# nekotab.com is also valid at orgslug.nekotab.com.
# Production configs may override these with stricter settings.
if SUBDOMAIN_BASE_DOMAIN:
    SESSION_COOKIE_DOMAIN = f".{SUBDOMAIN_BASE_DOMAIN}"
    CSRF_COOKIE_DOMAIN = f".{SUBDOMAIN_BASE_DOMAIN}"

# ==============================================================================
# Email (defaults; can be overridden in environment-specific settings)
# ==============================================================================

# Default from email for outbound messages; include display name for branding.
# This is the *platform* sender: password resets, receipts, payment reminders,
# campaigns, contact-form mail — anything about someone's NekoTab account
# rather than about a debate.
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', 'noreply@nekotab.com')

# Sender for tournament participant mail — private URLs, ballots, draws,
# motions, standings. Deliberately a *different* address from
# DEFAULT_FROM_EMAIL, which is shared by roughly twenty unrelated senders:
# splitting them is what keeps debate traffic (and its bounces and
# auto-replies) out of the platform support inbox.
#
# Only the address is used; NotificationQueueConsumer replaces the display
# name with the tournament's own short name, so participants see the
# tournament they signed up for rather than "NekoTab".
#
# Note this is *not* where replies go — Reply-To is set per tournament to that
# tournament's director, so a participant hitting reply reaches the person
# running their competition. See NotificationQueueConsumer._get_from_fields.
TOURNAMENT_FROM_EMAIL = os.environ.get('TOURNAMENT_FROM_EMAIL', 'tab-director@nekotab.com')

# Server email for error emails; default to from email
SERVER_EMAIL = os.environ.get('SERVER_EMAIL', DEFAULT_FROM_EMAIL)

# Comma-separated list of admin notification emails for operational alerts
_admin_emails = os.environ.get('ADMIN_NOTIFICATION_EMAILS', '').strip()
ADMIN_NOTIFICATION_EMAILS = [e.strip() for e in _admin_emails.split(',') if e.strip()] if _admin_emails else []

# Optional Reply-To header for outbound emails
REPLY_TO_EMAIL = os.environ.get('REPLY_TO_EMAIL', 'NekoTab Team <support@nekotab.com>')

# ==============================================================================
# Monetisation
# ==============================================================================
#
# NekoTab ran free and ad-supported for its first six months: 550+ tournaments,
# and effectively no revenue. Ninety days of AdSense data put the impression RPM
# at ~$0.199 against Bangladesh/Uganda/Malaysia-weighted traffic, which is a
# structural ceiling, not a tuning problem — a single $5 tournament out-earned
# the lifetime ad revenue of all but about three of the 451 tournaments in that
# window.
#
# So the ads are gone and the site is premium: one $5 payment per tournament,
# no advertising anywhere. Everything below the AdSense heading is kept, off,
# because reversing this decision should be an env-var change rather than a
# code archaeology exercise.

# ------------------------------------------------------------------------------
# NekoTab Premium
# ------------------------------------------------------------------------------

PREMIUM_ENABLED = _env_bool('PREMIUM_ENABLED', default=True)
PREMIUM_PRICE_LABEL = os.environ.get('PREMIUM_PRICE_LABEL') or '$5'
PREMIUM_PRICE_AMOUNT = os.environ.get('PREMIUM_PRICE_AMOUNT') or '5.00'
PREMIUM_CURRENCY = os.environ.get('PREMIUM_CURRENCY') or 'USD'

# The "NekoTab Premium — one tournament" Lemon Squeezy product.
PREMIUM_CHECKOUT_URL = os.environ.get('PREMIUM_CHECKOUT_URL') or (
    'https://nekotab.lemonsqueezy.com/checkout/buy/f3bd0a62-6291-44fb-98cb-e085f6be1afe'
)

# ------------------------------------------------------------------------------
# NekoTab plans (Basic / Pro / Club) — switch on at PLANS_LAUNCH_AT
# ------------------------------------------------------------------------------
# Until this instant the site behaves exactly as before (the paywall above) and
# every new plan feature is visible to superusers only, for previewing. From it
# on, plans in donations.plans decide what each tournament can do. Self-hosted
# copies without the donations app never restrict anything.
PLANS_LAUNCH_AT = os.environ.get('PLANS_LAUNCH_AT') or '2026-12-01T00:00:00+06:00'
PRO_CHECKOUT_URL = os.environ.get('PRO_CHECKOUT_URL') or (
    'https://store.nekotab.com/checkout/buy/b5c8df72-2d3e-4f89-b0f4-07e85efa27fb')
CLUB_CHECKOUT_URL = os.environ.get('CLUB_CHECKOUT_URL') or (
    'https://store.nekotab.com/checkout/buy/84d55fbb-a83c-445d-a679-a790d0a6424a')
PRO_PRICE_LABEL = os.environ.get('PRO_PRICE_LABEL') or '$15'
CLUB_PRICE_LABEL = os.environ.get('CLUB_PRICE_LABEL') or '$50'
CLUB_EXTRA_PRICE_LABEL = os.environ.get('CLUB_EXTRA_PRICE_LABEL') or '$5'

# NOTE: there is deliberately no PREMIUM_LAUNCH_AT setting any more.
#
# Grandfathering used to be a date comparison against that value, which made a
# single environment variable the only thing standing between 550+ existing
# tournaments and a paywall — and a wrong value failed silently until somebody
# was locked out mid-competition. It is now the `Tournament.grandfathered`
# column, snapshotted once by migration tournaments.0041. Nothing in the
# environment can move that set. Do not reintroduce a date here.

# ------------------------------------------------------------------------------
# Home-page tournament list
# ------------------------------------------------------------------------------
#
# About half of everything ever created on NekoTab is an abandoned setup with no
# teams and no debates. Listing those makes the front page look dead, so the
# list is drawn from tournaments that actually ran. Set SHOWCASE_AUTO_REAL=0 to
# go back to showing only what an admin has explicitly featured.
SHOWCASE_AUTO_REAL = _env_bool('SHOWCASE_AUTO_REAL', default=True)
SHOWCASE_MIN_TEAMS = int(os.environ.get('SHOWCASE_MIN_TEAMS') or 4)
# At least one debate. Teams alone is not evidence a tournament ran — the two
# biggest by team count have hundreds of teams between them and zero debates.
SHOWCASE_MIN_DEBATES = int(os.environ.get('SHOWCASE_MIN_DEBATES') or 1)

# ------------------------------------------------------------------------------
# Manual bKash payments
# ------------------------------------------------------------------------------
#
# Most NekoTab users are in Bangladesh, where cards are the exception and bKash
# is the default. A personal bKash account has no callback and no trustworthy
# API, so this flow is deliberately manual: the payer submits their TrxID, a
# human checks it against the bKash app, and approval mints a single-use promo
# code. Nothing is granted automatically at any point.
BKASH_MANUAL_ENABLED = _env_bool('BKASH_MANUAL_ENABLED', default=True)
BKASH_PERSONAL_NUMBER = os.environ.get('BKASH_PERSONAL_NUMBER') or '01324202591'
# Above the $5 equivalent to absorb the bKash send-money fee, so the amount
# that actually lands is not short.
BKASH_AMOUNT_BDT = int(os.environ.get('BKASH_AMOUNT_BDT') or 510)
# From the plans launch: Pro ($15) and Club ($50 a year) by bKash.
BKASH_PRO_AMOUNT_BDT = int(os.environ.get('BKASH_PRO_AMOUNT_BDT') or 1600)
BKASH_CLUB_AMOUNT_BDT = int(os.environ.get('BKASH_CLUB_AMOUNT_BDT') or 6000)

# ------------------------------------------------------------------------------
# Demo tournaments
# ------------------------------------------------------------------------------
#
# A throwaway tournament anyone can spin up to see what NekoTab does before
# paying for it. Never paywalled — a trial you have to pay for is not a trial —
# and deleted automatically, which is what keeps "unlimited" affordable.
DEMO_TOURNAMENT_ENABLED = _env_bool('DEMO_TOURNAMENT_ENABLED', default=True)
DEMO_TOURNAMENT_LIFETIME_HOURS = int(os.environ.get('DEMO_TOURNAMENT_LIFETIME_HOURS') or 3)
# How many demos an account may create **in total, ever**. Not a concurrency
# limit: once these are used they do not come back when the demos expire.
#
# Counted from tournaments.DemoTournamentLog, which keeps a row per demo
# created and survives the tournament's deletion — counting live tournaments
# would reset the tally every few hours and enforce nothing.
#
# To grant somebody more (support, a workshop, a genuine mistake), delete their
# rows in that table. Set to 0 to remove the limit entirely.
DEMO_TOURNAMENT_LIFETIME_LIMIT = int(os.environ.get('DEMO_TOURNAMENT_LIFETIME_LIMIT') or 3)
DEMO_TOURNAMENT_NAME = os.environ.get('DEMO_TOURNAMENT_NAME') or 'Demo Tournament'
DEMO_TOURNAMENT_SLUG_PREFIX = os.environ.get('DEMO_TOURNAMENT_SLUG_PREFIX') or 'demo'
# Enough rounds to see a draw, a tab and a break without waiting for setup.
DEMO_TOURNAMENT_PRELIM_ROUNDS = int(os.environ.get('DEMO_TOURNAMENT_PRELIM_ROUNDS') or 3)
DEMO_TOURNAMENT_BREAK_SIZE = int(os.environ.get('DEMO_TOURNAMENT_BREAK_SIZE') or 4)

# Days a newly created tournament stays unlocked before payment is required.
# Ships at 0 — pay to run, as intended. It exists as a one-env-var lever to
# soften the launch if new-tournament creation falls off a cliff.
PREMIUM_TRIAL_DAYS = int(os.environ.get('PREMIUM_TRIAL_DAYS') or 0)

# Paths under a tournament that stay free forever, even unpaid. Payment buys
# the director's workspace; it does not buy the audience's right to read the
# draw. Participants must never be locked out of a tournament, and these public
# pages are most of the site's traffic and all of its SEO.
PREMIUM_ALWAYS_FREE_PATTERNS = (
    r'^/premium/',
    r'^/donations/',
    r'^/accounts/',
    r'^/api/',
    r'^/static/',
    r'^/media/',
    r'^/django-admin/',
    r'^/jet',
)

# ------------------------------------------------------------------------------
# AdSense — switched off at the premium launch (2026-07-26).
# ------------------------------------------------------------------------------
#
# Left wired up but disabled. Every ad template is gated on the `ads_enabled`
# context flag, which this switch drives, so flipping ADSENSE_ENABLED=1 in the
# environment brings the whole placement system back with no code change.
ADSENSE_ENABLED = _env_bool('ADSENSE_ENABLED', default=False)
ADSENSE_PUBLISHER_ID = os.environ.get('ADSENSE_PUBLISHER_ID') or 'ca-pub-3087866699649469'

# Turn Auto ads OFF in the AdSense dashboard (Ads -> your site -> Auto ads).
# The loader script still has to load: the manual units need it. It is
# included once in base.html; templates carry only the <ins> blocks.
#
# One AdSense display unit per placement, so reporting shows which position
# actually earns.
# `or` rather than a get() default: docker-compose passes unset variables
# through as empty strings, which would otherwise blank these and silently
# break every ad unit.
ADSENSE_SLOT_CONTENT = os.environ.get('ADSENSE_SLOT_CONTENT') or '1572534718'
ADSENSE_SLOT_FOOTER = os.environ.get('ADSENSE_SLOT_FOOTER') or '5611163716'
ADSENSE_SLOT_TABLE = os.environ.get('ADSENSE_SLOT_TABLE') or '7786469134'
ADSENSE_SLOT_ANCHOR = os.environ.get('ADSENSE_SLOT_ANCHOR') or '2989558169'

# Paths that get the sticky anchor but no in-content units: ballot and
# feedback submission, registration, check-in. Inline units beside form fields
# invite accidental clicks (an AdSense policy risk) and these are the screens
# where disruption costs a live tournament real time.
ADS_ANCHOR_ONLY_PATHS = (
    # Tab-director data entry. These are monetised — the anchor still runs —
    # but no in-content units, because a unit beside a form field invites
    # accidental clicks, which is the fastest route to an AdSense strike.
    r'/admin/import/',
    r'/admin/results/',
    r'/admin/availability/',
    r'/admin/options/',
    r'/admin/preformedpanels/',
    r'/admin/allocat',
    # Public / participant-facing forms.
    r'/ballot',
    r'/checkins?/',
    r'/privateurls/',
    r'/registration/',
    r'/feedback/add',
    r'/add/feedback',
    r'/edit/',
    r'/create/',
)

# Paths with no ads at all — not even the loader script.
#
# The tab-director workspace under /admin/ is deliberately NOT here: the
# director is the person who can pay, so they have to see what they are
# paying to remove. Their data-entry screens are in ADS_ANCHOR_ONLY_PATHS
# above, which keeps the anchor but drops in-content units.
#
# What remains: auth, payment, machine endpoints, and our own ad-removal page.
ADS_DISABLED_PATHS = (
    r'^/accounts/',
    r'^/api/',
    r'^/jet',
    r'^/django-admin/',
    r'^/donations/',
    r'^/donate',
    # Purchase pages, both products. Serving an ad on the page where somebody
    # is entering card details competes with the sale and looks cheap.
    r'^/premium/',
    r'^/bkash',
    r'/tickets/.*/buy',
    r'/password',
    r'/login',
    r'/logout',
)

# The $5 one-time "remove ads from this tournament" product.
ADS_REMOVAL_CHECKOUT_URL = os.environ.get('ADS_REMOVAL_CHECKOUT_URL') or (
    'https://nekotab.lemonsqueezy.com/checkout/buy/982ee49b-d32f-48a3-b399-dd6134838cf5'
)
ADS_REMOVAL_PRICE_LABEL = os.environ.get('ADS_REMOVAL_PRICE_LABEL') or '$5'

# ==============================================================================
# SEO / Canonical
# ==============================================================================

# Public site base URL for canonical tags and sitemap domain hints
SITE_BASE_URL = os.environ.get('SITE_BASE_URL', 'https://nekotab.com').rstrip('/')

# ==============================================================================
# Tournament Retention / Auto-cleanup
# ==============================================================================

# Number of days after creation before a tournament becomes eligible for
# automatic deletion.  Set to 0 to disable retention enforcement.
TOURNAMENT_RETENTION_DAYS = int(os.environ.get('TOURNAMENT_RETENTION_DAYS', '0'))

# DELETE_ONLY  — delete without exporting
# EXPORT_THEN_DELETE — export archive first, then delete
TOURNAMENT_RETENTION_MODE = os.environ.get('TOURNAMENT_RETENTION_MODE', 'EXPORT_THEN_DELETE')

# CSV  — multi-CSV zip archive  (default, no external deps)
# JSON — single structured JSON file
TOURNAMENT_EXPORT_FORMAT = os.environ.get('TOURNAMENT_EXPORT_FORMAT', 'CSV')

# LOCAL_MEDIA   — save to MEDIA_ROOT/archives/
# S3_COMPATIBLE — use boto3 + env vars (AWS_ACCESS_KEY_ID, etc.)
TOURNAMENT_EXPORT_STORAGE = os.environ.get('TOURNAMENT_EXPORT_STORAGE', 'LOCAL_MEDIA')

# Grace period in hours before a scheduled tournament is actually deleted.
TOURNAMENT_RETENTION_GRACE_HOURS = int(os.environ.get('TOURNAMENT_RETENTION_GRACE_HOURS', '24'))

# Comma-separated list of extra emails to notify about deletions (in addition
# to the tournament owner).
_notify_raw = os.environ.get('TOURNAMENT_EXPORT_NOTIFY_EMAILS', '').strip()
TOURNAMENT_EXPORT_NOTIFY_EMAILS = [e.strip() for e in _notify_raw.split(',') if e.strip()] if _notify_raw else []

# S3-compatible storage settings (only used when TOURNAMENT_EXPORT_STORAGE == 'S3_COMPATIBLE')
TOURNAMENT_EXPORT_S3_BUCKET = os.environ.get('TOURNAMENT_EXPORT_S3_BUCKET', '')
TOURNAMENT_EXPORT_S3_ENDPOINT = os.environ.get('TOURNAMENT_EXPORT_S3_ENDPOINT', '')
TOURNAMENT_EXPORT_S3_REGION = os.environ.get('TOURNAMENT_EXPORT_S3_REGION', 'auto')

# ==============================================================================
# Brute-Force Protection (django-axes)
# ==============================================================================

AXES_FAILURE_LIMIT = 10
AXES_COOLOFF_TIME = 1                 # 1-hour lockout
AXES_LOCKOUT_PARAMETERS = [['ip_address']]
AXES_RESET_ON_SUCCESS = True
AXES_VERBOSE = False
