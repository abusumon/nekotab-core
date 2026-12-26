import datetime
import logging
import re
import uuid
from typing import Union

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Count, F, Prefetch, Q
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from dynamic_preferences.exceptions import CachedValueNotFound

from draw.types import DebateSide
from participants.models import Person
from utils.managers import LookupByNameFieldsMixin
from utils.models import UniqueConstraint

logger = logging.getLogger(__name__)

# Compiled DNS-label regex (RFC 952 / 1123).
_DNS_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$')

# Names people give a tournament they are only trying things out with, e.g.
# "Test Tournament", "Testing tourney", "dummy 1", "SAMPLE DEBATES 2026" (or under
# three characters). Used only to keep them out of search engines.
_TEST_NAME_RE = r'(^|[^a-z])(test|testing|dummy|sample|demo|asdf)([^a-z]|$)|^.{0,2}$'


PROHIBITED_TOURNAMENT_SLUGS = [
    'jet', 'database', 'admin', 'accounts', 'summernote',  # System
    'www', 'media',  # Reserved subdomains
    'start', 'create', 'load-demo', # Setup Wizards
    'tournament', 'notifications', 'archive', 'api', # Cross-Tournament app's view roots
    'favicon.ico', 'robots.txt',  # Files that must be at top level
    '__debug__', 'static', 'style', 'i18n', 'jsi18n',  # Misc
    'forum', 'motions-bank',  # Global apps
    'analytics', 'campaigns',  # Admin apps
    'mcp', 'oauth', 'agent', '.well-known', 'emet', 'portal', 'team', 'competitions', 'join', 'club', 'weekly', 'debaters', 'server', 'hq',  # AI connector, OAuth, NekoTab portal
]


def normalize_slug(value):
    """Normalise an arbitrary string into a DNS-safe tournament slug.

    - lowercases
    - replaces spaces/underscores with hyphens
    - strips invalid characters
    - collapses multiple hyphens
    - trims leading/trailing hyphens
    """
    import re as _re
    s = value.lower().strip()
    s = _re.sub(r'[\s_]+', '-', s)           # spaces/underscores → hyphens
    s = _re.sub(r'[^a-z0-9-]', '', s)        # strip invalid chars
    s = _re.sub(r'-{2,}', '-', s)            # collapse multiple hyphens
    s = s.strip('-')                          # trim leading/trailing hyphens
    return s or 'tournament'


def validate_tournament_slug(value):
    if value.lower() in PROHIBITED_TOURNAMENT_SLUGS:
        raise ValidationError(_("You can't use this as a tournament slug, "
            "because it's reserved for a Tabbycat system URL. Please try "
            "another one."))


def validate_dns_safe_slug(value):
    """Validate that a slug is safe for DNS subdomain routing.

    This validator is applied to NEW tournaments to ensure all future slugs
    work with subdomain routing.  Existing tournaments with non-compliant
    slugs are grandfathered (this validator is only called during form
    validation, not on every ``save()``).
    """
    if not value:
        raise ValidationError(_("Slug cannot be empty."))
    if '_' in value:
        suggested = normalize_slug(value)
        raise ValidationError(
            _("Slugs cannot contain underscores (they break subdomain "
              "routing). Try: \"%(suggested)s\""),
            params={'suggested': suggested},
            code='underscore',
        )
    if value != value.lower():
        suggested = normalize_slug(value)
        raise ValidationError(
            _("Slugs must be lowercase for consistent URLs. "
              "Try: \"%(suggested)s\""),
            params={'suggested': suggested},
            code='uppercase',
        )
    if not _DNS_LABEL_RE.match(value):
        suggested = normalize_slug(value)
        raise ValidationError(
            _("Slug must start and end with a letter or number, and contain "
              "only lowercase letters, numbers, and hyphens. "
              "Try: \"%(suggested)s\""),
            params={'suggested': suggested},
            code='dns_unsafe',
        )


class TournamentQuerySet(models.QuerySet):
    """Custom queryset that adds tenant-isolation helpers."""

    def public(self):
        """Tournaments fit to show the world: listed, active, not throwaway.

        Use this for the homepage showcase, the sitemap, and anything else
        that advertises tournaments to people who have no relationship with
        them. Demo tournaments are excluded because they are deleted within
        hours — listing them means publishing URLs that 404 by the afternoon,
        and filling the showcase with other people's scratch work.
        """
        return self.filter(active=True, is_listed=True, is_demo=False)

    def real(self):
        """Tournaments that actually ran, as opposed to empty shells.

        Roughly half of everything ever created on NekoTab is an abandoned
        setup: at the time of writing, 267 of 570 have no teams at all and 336
        have no debates. Listing those makes the site look like a graveyard.

        The bar is teams *and* at least one debate. Teams alone is not enough —
        the two largest tournaments by team count are a 131-team entry named
        "Hi" and a 150-team one with 110 rounds, neither of which ever ran a
        single debate. A debate existing is the cheapest reliable evidence that
        somebody used the thing for its purpose.
        """
        from django.conf import settings as _settings
        min_teams = int(getattr(_settings, 'SHOWCASE_MIN_TEAMS', 4) or 0)
        min_debates = int(getattr(_settings, 'SHOWCASE_MIN_DEBATES', 1) or 0)
        return (self.filter(active=True, is_demo=False)
                .annotate(_n_teams=Count('team', distinct=True),
                          _n_debates=Count('round__debate', distinct=True))
                .filter(_n_teams__gte=min_teams, _n_debates__gte=min_debates))

    def indexable(self):
        """Tournaments whose pages search engines may index.

        The sitemap and the ``noindex`` tag both use this, so they cannot disagree
        (on 2026-12-18 the sitemap listed 30 tournaments whose own page said
        "noindex"). The bar is a tournament a stranger could learn something from:
        enough teams, at least two rounds with results, and something published to
        read. A director's own "Include site in search engines" setting is checked
        separately, because it applies however good the tournament is.
        """
        from django.conf import settings as _settings
        from options.models import TournamentPreferenceModel
        from results.models import BallotSubmission
        min_teams = int(getattr(_settings, 'INDEX_MIN_TEAMS', 6) or 0)
        min_rounds = int(getattr(_settings, 'INDEX_MIN_ROUNDS', 2) or 0)
        published = TournamentPreferenceModel.objects.filter(
            instance_id=models.OuterRef('pk'), section__in=('public_features', 'tab_release'),
        ).filter(
            Q(name__in=('team_tab_released', 'speaker_tab_released', 'motion_tab_released', 'public_results',
                        'public_motions', 'public_team_standings', 'public_breaking_teams'), raw_value='True')
            | (Q(name='public_draw') & ~Q(raw_value__in=('', 'off'))))
        run_rounds = (Round.objects.filter(tournament_id=models.OuterRef('pk'))
                      .filter(Q(completed=True) | models.Exists(BallotSubmission.objects.filter(
                          debate__round_id=models.OuterRef('pk'), confirmed=True)))
                      .order_by().values('tournament_id').annotate(n=Count('pk')).values('n'))
        return (self.filter(active=True, is_demo=False)
                .exclude(name__iregex=_TEST_NAME_RE)
                .annotate(_i_teams=Count('team', distinct=True),
                          _i_rounds=Coalesce(models.Subquery(run_rounds), 0))
                .filter(models.Exists(published), _i_teams__gte=min_teams, _i_rounds__gte=min_rounds))

    def showcase(self):
        """Tournaments to list on the home page.

        Manually featured ones (``is_publicly_listed``) plus, when
        ``SHOWCASE_AUTO_REAL`` is on, every tournament that actually ran. The
        manual flag is kept as a pin rather than replaced, so a tournament can
        be featured deliberately even if it does not clear the bar — a brand new
        one with no debates yet, for instance.

        ``is_demo=False`` is not negotiable and is not merely a default: demos
        are deleted within hours, so listing one publishes a link that 404s by
        the afternoon. It stays in the WHERE clause rather than relying on the
        flag never being set on a demo.
        """
        from django.conf import settings as _settings
        base = self.filter(active=True, is_demo=False, hidden_from_home=False)
        if not getattr(_settings, 'SHOWCASE_AUTO_REAL', True):
            return base.filter(is_publicly_listed=True)
        min_teams = int(getattr(_settings, 'SHOWCASE_MIN_TEAMS', 4) or 0)
        min_debates = int(getattr(_settings, 'SHOWCASE_MIN_DEBATES', 1) or 0)
        # Tournaments created from SHOWCASE_LIST_ALL_SINCE on are listed
        # automatically: until their date (the last day, for multi-day events)
        # whatever they have, and after it only with at least two teams. One
        # without a date needs more than two teams (an empty or two-team test
        # tab is not worth a visitor's click). Older ones keep the bar above,
        # so years of abandoned test tournaments don't flood the list.
        from django.db.models.functions import Coalesce as _Coalesce
        from django.utils import timezone as _tz
        since = _showcase_list_all_since(_settings)
        today = _tz.localdate()
        new_min_teams = int(getattr(_settings, 'SHOWCASE_NEW_MIN_TEAMS', 3) or 0)
        after_min_teams = int(getattr(_settings, 'SHOWCASE_AFTER_DATE_MIN_TEAMS', 2) or 0)
        return (base
                .annotate(_n_teams=Count('team', distinct=True),
                          _n_debates=Count('round__debate', distinct=True),
                          _last_day=_Coalesce('metadata__event_end_date', 'metadata__event_start_date'))
                .filter(Q(is_publicly_listed=True)
                        | Q(_n_teams__gte=min_teams, _n_debates__gte=min_debates)
                        | (Q(created_at__gte=since)
                           & (Q(_last_day__gte=today)
                              | Q(_last_day__lt=today, _n_teams__gte=after_min_teams)
                              | Q(_last_day__isnull=True, _n_teams__gte=new_min_teams)))))

    def expired_demos(self, now=None):
        """Demo tournaments whose lifetime has run out."""
        from django.utils import timezone as _tz
        return self.filter(
            is_demo=True,
            expires_at__isnull=False,
            expires_at__lt=now or _tz.now(),
        )

    def live_demos_for(self, user, now=None):
        """A user's demo tournaments that have not yet expired.

        Informational only — the lifetime allowance is counted from
        :class:`DemoTournamentLog`, not from this. Demos are deleted a few
        hours after creation, so a count of surviving tournaments would reset
        itself and could never enforce a lifetime limit.
        """
        from django.utils import timezone as _tz
        if user is None or not getattr(user, 'is_authenticated', False):
            return self.none()
        return self.filter(
            owner=user,
            is_demo=True,
            expires_at__gt=now or _tz.now(),
        )

    def visible_to(self, user):
        """Return tournaments *user* is allowed to see.

        Visibility rules (at least one must match):
        1. ``tournament.owner == user``
        2. User has a tournament-scoped role (``UserPermission`` or ``Group``
           membership)
        3. User is a member of the tournament's organization
        4. ``tournament.is_listed`` is True (public showcase)
        5. User is a superuser (sees everything)

        Anonymous users see only listed tournaments.
        """
        from organizations.models import OrganizationMembership
        from users.models import Membership, UserPermission
        qs = self.filter(active=True)

        if user is None or not user.is_authenticated:
            # Demos are excluded here as well as being is_listed=False by
            # construction: this is the query that decides what a stranger can
            # enumerate, and it should not depend on a demo never having had
            # its listed flag flipped.
            return qs.filter(is_listed=True, is_demo=False)

        if user.is_superuser:
            return qs

        permission_ids = (
            UserPermission.objects
            .filter(user=user)
            .values_list('tournament_id', flat=True)
        )
        membership_ids = (
            Membership.objects
            .filter(user=user)
            .values_list('group__tournament_id', flat=True)
        )
        org_ids = (
            OrganizationMembership.objects
            .filter(user=user)
            .values_list('organization_id', flat=True)
        )

        return qs.filter(
            Q(owner=user)
            | Q(id__in=permission_ids)
            | Q(id__in=membership_ids)
            | Q(organization_id__in=org_ids)
            | Q(is_listed=True)
        ).distinct()


    def nav_for_user(self, user):
        """Return visible tournaments annotated with per-user permission flags.

        Produces a **single SQL query** with boolean ``Exists()`` subquery
        annotations — no N+1, no Python loops.

        Annotated fields on each row:
          - ``user_can_admin``  – admin-level access (org OWNER/ADMIN, tournament owner, direct perm/group)
          - ``user_can_assist`` – assistant-level access (adds org MEMBER)
          - ``user_can_edit_db`` – mirrors ``user_can_admin``
        """
        from django.db.models import BooleanField, Case, Exists, F, OuterRef, Value, When
        from organizations.models import OrganizationMembership
        from users.models import Membership, UserPermission

        qs = self.visible_to(user)

        if user is None or not getattr(user, 'is_authenticated', False):
            return qs.annotate(
                user_can_admin=Value(False, output_field=BooleanField()),
                user_can_assist=Value(False, output_field=BooleanField()),
                user_can_edit_db=Value(False, output_field=BooleanField()),
            ).only('id', 'slug', 'name', 'short_name')

        if user.is_superuser:
            return qs.annotate(
                user_can_admin=Value(True, output_field=BooleanField()),
                user_can_assist=Value(True, output_field=BooleanField()),
                user_can_edit_db=Value(True, output_field=BooleanField()),
            ).only('id', 'slug', 'name', 'short_name')

        # --- Correlated subqueries (run inside the single SELECT) ----------
        org_admin_sq = OrganizationMembership.objects.filter(
            user=user,
            organization_id=OuterRef('organization_id'),
            role__in=[OrganizationMembership.Role.CREATOR, OrganizationMembership.Role.OWNER,
                      OrganizationMembership.Role.ADMIN],
        )
        org_member_sq = OrganizationMembership.objects.filter(
            user=user,
            organization_id=OuterRef('organization_id'),
            role__in=[OrganizationMembership.Role.CREATOR, OrganizationMembership.Role.OWNER,
                      OrganizationMembership.Role.ADMIN,
                      OrganizationMembership.Role.MODERATOR, OrganizationMembership.Role.TABMASTER,
                      OrganizationMembership.Role.EDITOR,
                      OrganizationMembership.Role.MEMBER],
        )
        direct_perm_sq = UserPermission.objects.filter(
            user=user,
            tournament_id=OuterRef('pk'),
        )
        group_sq = Membership.objects.filter(
            user=user,
            group__tournament_id=OuterRef('pk'),
        )

        can_admin = Case(
            When(owner=user, then=Value(True)),
            When(Exists(org_admin_sq), then=Value(True)),
            When(Exists(direct_perm_sq), then=Value(True)),
            When(Exists(group_sq), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        can_assist = Case(
            When(owner=user, then=Value(True)),
            When(Exists(org_member_sq), then=Value(True)),
            When(Exists(direct_perm_sq), then=Value(True)),
            When(Exists(group_sq), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )

        return qs.annotate(
            user_can_admin=can_admin,
            user_can_assist=can_assist,
        ).annotate(
            user_can_edit_db=F('user_can_admin'),
        ).only('id', 'slug', 'name', 'short_name')


class TournamentManager(models.Manager.from_queryset(TournamentQuerySet)):
    pass


#: Cache for the home-page showcase. The home page is the single most-visited
#: page on the site, so this query must not run per request.
SHOWCASE_CACHE_KEY = 'homepage:showcase:v3'
SHOWCASE_CACHE_TTL = 300  # seconds
#: Hard ceiling on how many tournaments the showcase will ever hold. The home
#: page shows the first few and reveals the rest on request, with a search box.
SHOWCASE_MAX = 300


def _public_org_name(name):
    name = (name or '').strip()
    return '' if name.lower().endswith("'s organization") else name


def _showcase_list_all_since(settings_obj):
    import datetime
    raw = getattr(settings_obj, 'SHOWCASE_LIST_ALL_SINCE', '2026-11-17')
    try:
        day = datetime.date.fromisoformat(str(raw))
    except ValueError:
        day = datetime.date(2026, 11, 17)
    from django.utils import timezone as _tz
    return _tz.make_aware(datetime.datetime.combine(day, datetime.time.min))


def get_showcase_tournaments(limit=SHOWCASE_MAX):
    """Return lightweight dicts for the home-page showcase, cached.

    Dicts rather than model instances: this is cached, and pickling ORM objects
    into the cache is how you end up serving a stale object that is missing a
    field added by a later migration.
    """
    from django.core.cache import cache

    limit = max(0, min(int(limit or 0), SHOWCASE_MAX))
    if not limit:
        return []

    cached = cache.get(SHOWCASE_CACHE_KEY)
    if cached is not None:
        return cached[:limit]

    rows = []
    try:
        # Soonest event first, and tournaments with no date set last rather
        # than first — an unset date sorts as NULL, which Postgres would
        # otherwise put at the top and fill the list with undated entries.
        # Ordered by date, not creation, because this is a tournament listing:
        # what a reader wants is "what is on next".
        # Manually featured first, then soonest event, then newest. Almost
        # nothing has a date yet, so `-created_at` is doing most of the work
        # and keeps the list looking current rather than frozen.
        import datetime
        from django.utils import timezone as _tz
        today = _tz.localdate()
        # Newest first from the database (so the cap drops the oldest), then
        # arranged for reading below: on now, then coming up (soonest first),
        # then everything else (most recent first).
        qs = (Tournament.objects.showcase()
              .select_related('organization', 'metadata')
              .order_by('-created_at', '-id')[:SHOWCASE_MAX])
        for t in qs:
            meta = getattr(t, 'metadata', None)
            start = getattr(meta, 'event_start_date', None)
            end = getattr(meta, 'event_end_date', None) or start
            if start and start <= today <= end:
                status = 'live'
            elif start and start > today:
                status = 'upcoming'
            elif start:
                status = 'past'
            else:
                status = ''
            rows.append({
                'status': status,
                'id': t.pk,
                'name': t.name,
                'short_name': t.short_name or t.name,
                'slug': t.slug,
                # view_url is subdomain-aware and already falls back to the
                # path form for DNS-unsafe slugs.
                'url': t.view_url,
                # Personal workspaces are auto-named "<username>'s Organization";
                # that reads as noise on a public list, so only real names show.
                'organization': _public_org_name(getattr(t.organization, 'name', '')),
                'created_at': t.created_at,
                'start_date': getattr(meta, 'event_start_date', None),
                'end_date': getattr(meta, 'event_end_date', None),
                'venue': getattr(meta, 'venue', '') or '',
            })
    except Exception:
        logger.exception('Could not build the home-page showcase; rendering none')
        return []

    def _key(r):
        created = r['created_at'].date() if r['created_at'] else datetime.date.min
        if r['status'] == 'live':
            return (0, r['start_date'].toordinal())
        if r['status'] == 'upcoming':
            return (1, r['start_date'].toordinal())
        return (2, -(r['start_date'] or created).toordinal())
    rows.sort(key=_key)

    cache.set(SHOWCASE_CACHE_KEY, rows, SHOWCASE_CACHE_TTL)
    return rows[:limit]


#: Home-page counters. Cached for the same reason the showcase is: this runs on
#: the single most-visited page on the site.
STATS_CACHE_KEY = 'homepage:stats:v1'
STATS_CACHE_TTL = 600  # seconds


def get_homepage_stats():
    """Return counts for the home-page stat strip.

    ``tournaments`` counts everything ever created except demos — the honest
    answer to "how many tournaments have been run on this", including the ones
    that were set up and abandoned, because they were still created by a real
    person deciding to try it.

    ``tournaments_run`` is the narrower figure: the ones that actually held a
    debate. Kept separate rather than blended, so neither number is quietly
    doing the other's job.

    Returns zeros on any failure — a broken counter must not take down the
    home page, and a missing number is better than a wrong one.
    """
    from django.core.cache import cache

    cached = cache.get(STATS_CACHE_KEY)
    if cached is not None:
        return cached

    stats = {'tournaments': 0, 'tournaments_run': 0}
    try:
        stats['tournaments'] = Tournament.objects.filter(is_demo=False).count()
        stats['tournaments_run'] = Tournament.objects.real().count()
    except Exception:
        logger.exception('Could not compute home-page stats; showing none')
        return {'tournaments': 0, 'tournaments_run': 0}

    cache.set(STATS_CACHE_KEY, stats, STATS_CACHE_TTL)
    return stats


class Tournament(models.Model):
    name = models.CharField(max_length=100,
        verbose_name=_("name"),
        help_text=_("The full name, e.g. \"Australasian Intervarsity Debating Championships 2016\""))
    short_name = models.CharField(max_length=25, blank=True, default="",
        verbose_name=_("short name"),
        help_text=_("The name used in the menu, e.g. \"Australs 2016\""))
    seq = models.IntegerField(blank=True, null=True,
        verbose_name=_("sequence number"),
        help_text=_("A number that determines the relative order in which tournaments are displayed on the homepage."))
    slug = models.SlugField(unique=True, validators=[validate_tournament_slug, validate_dns_safe_slug],
        verbose_name=_("slug"),
        help_text=_("The sub-URL of the tournament. Use only lowercase letters, numbers, and hyphens, e.g. \"australs-2016\""))
    active = models.BooleanField(verbose_name=_("active"), default=True, db_index=True)
    owner = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='owned_tournaments',
        verbose_name=_("owner"),
        help_text=_("The user who created and owns this tournament (for payment/billing purposes)"))
    organization = models.ForeignKey(
        'organizations.Organization', on_delete=models.PROTECT,
        related_name='tournaments',
        verbose_name=_("organization"),
        help_text=_("The organization this tournament belongs to. "
                    "All org members get access based on their org role."))
    created_at = models.DateTimeField(auto_now_add=True, null=True,
        verbose_name=_("created at"),
        help_text=_("When this tournament was created"))

    # ── Demo tournaments ────────────────────────────────────────────────
    is_demo = models.BooleanField(default=False, db_index=True,
        verbose_name=_("demo tournament"),
        help_text=_("A throwaway tournament for trying NekoTab out. Never "
                    "paywalled, never publicly listed, and deleted "
                    "automatically once expires_at passes."))
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True,
        verbose_name=_("expires at"),
        help_text=_("When this tournament is automatically deleted. Only set "
                    "on demo tournaments."))

    # ── Monetisation ────────────────────────────────────────────────────
    grandfathered = models.BooleanField(default=False,
        verbose_name=_("grandfathered (free forever)"),
        help_text=_("Set on every tournament that already existed when NekoTab "
                    "Premium launched. These are free forever and are never "
                    "paywalled. Set once by a data migration — do not set it by "
                    "hand to give away access; record a payment instead."))

    # ── Public showcase ─────────────────────────────────────────────────
    #
    # Distinct from `is_listed` below, which is an *access* flag: it decides
    # whether a stranger may read this tournament's pages at all. This one is a
    # *promotion* flag: whether we advertise it on the home page. A tournament
    # can be publicly readable without being something we choose to feature,
    # and the two are toggled by different people for different reasons —
    # is_listed by the director, this one by us.
    #
    # Showcasing a tournament that is not also `is_listed` would publish a link
    # anonymous visitors cannot open, so the admin toggle sets both together.
    is_publicly_listed = models.BooleanField(default=False, db_index=True,
        verbose_name=_("featured on the home page"),
        help_text=_("If enabled, this tournament appears in the public showcase "
                    "on the NekoTab home page. Demo tournaments are never "
                    "shown, whatever this says."))
    hidden_from_home = models.BooleanField(default=False,
        verbose_name=_("hidden from the home page"),
        help_text=_("Keeps this tournament off the home page list, even if it "
                    "would otherwise be listed or featured. Its pages stay "
                    "exactly as visible as before."))

    # ── Isolation / visibility ──────────────────────────────────────────
    is_listed = models.BooleanField(default=False,
        db_index=True,
        verbose_name=_("publicly listed"),
        help_text=_("If enabled, this tournament appears in the public showcase "
                    "and is visible to all users (even those without a role)."))

    # ── Retention / auto-cleanup ────────────────────────────────────────
    retention_exempt = models.BooleanField(default=False,
        verbose_name=_("exempt from auto-deletion"),
        help_text=_("If enabled, this tournament will never be automatically "
                    "deleted by the retention policy."))
    scheduled_for_deletion_at = models.DateTimeField(null=True, blank=True,
        verbose_name=_("scheduled for deletion at"),
        help_text=_("If set, the tournament is in the grace period and will be "
                    "deleted after this timestamp."))

    objects = TournamentManager()

    class Meta:
        verbose_name = _('tournament')
        verbose_name_plural = _('tournaments')
        ordering = ['seq']

    def __init__(self, *args, **kwargs):
        self._prefs = {}
        return super().__init__(*args, **kwargs)

    def __str__(self):
        if self.short_name:
            return str(self.short_name)
        else:
            return str(self.name)

    def clean(self):
        super().clean()
        from organizations.models import Organization
        if Organization.objects.filter(
            slug__iexact=self.slug, is_workspace_enabled=True,
        ).exists():
            raise ValidationError({
                'slug': _("This slug is already in use by an organization workspace."),
            })

    # --------------------------------------------------------------------------
    # Properties related to preferences
    # --------------------------------------------------------------------------

    def pref(self, name):
        """Keep a record in this instance, to avoid hitting the cache
        unnecessarily. Note that this means that, if a tournament preference is
        changed, an instance of the Tournament (Python) object that has already
        queries that preference value won't pick up on the change."""
        try:
            return self._prefs[name]
        except KeyError:
            self._prefs[name] = self._read_pref(name)
            return self._prefs[name]

    def _read_pref(self, name):
        """One preference. If it isn't cached, none of them are likely to be, so
        load them all with one query instead of one query each."""
        manager = self.preferences
        identifier = manager.registry.get_by_name(name).identifier()
        try:
            return manager.from_cache(*manager.parse_lookup(identifier))
        except CachedValueNotFound:
            return manager.load_from_db(cache=True)[identifier]

    @property
    def demo_seconds_remaining(self):
        """Seconds until this demo is deleted, or None if it is not a demo.

        Clamped at zero rather than going negative: between expiry and the
        next cleanup run the tournament still exists, and a banner counting
        upwards from "-14 minutes" reads like a bug.
        """
        if not self.is_demo or self.expires_at is None:
            return None
        from django.utils import timezone as _tz
        return max(0, int((self.expires_at - _tz.now()).total_seconds()))

    @property
    def demo_expiry_label(self):
        """Human phrasing of the time left, e.g. "2 hours 41 minutes"."""
        remaining = self.demo_seconds_remaining
        if remaining is None:
            return ''
        if remaining <= 0:
            return _("any moment now")
        hours, minutes = divmod(remaining // 60, 60)
        if hours and minutes:
            return _("%(h)d hours %(m)d minutes") % {'h': hours, 'm': minutes}
        if hours:
            return _("%(h)d hours") % {'h': hours}
        return _("%(m)d minutes") % {'m': max(1, minutes)}

    @property
    def sides(self) -> Union[list[DebateSide], list[int]]:
        """Returns a list of side codes."""
        option = self.pref('teams_in_debate')
        if option == 2:
            return [DebateSide.AFF, DebateSide.NEG]
        elif option == 4:
            return [DebateSide.OG, DebateSide.OO, DebateSide.CG, DebateSide.CO]
        else:
            return list(range(option))

    @property
    def last_substantive_position(self):
        """Returns the number of substantive speakers."""
        return self.pref('substantive_speakers')

    @property
    def reply_position(self):
        """If there is a reply position, returns one more than the number of
        substantive speakers. If there is no reply position, returns None."""
        if self.pref('reply_scores_enabled'):
            return self.pref('substantive_speakers') + 1
        else:
            return None

    @property
    def positions(self):
        """Guaranteed to be consecutive numbers starting at one. Includes the
        reply speaker."""
        speaker_positions = 1 + self.pref('substantive_speakers')
        if self.pref('reply_scores_enabled') is True:
            speaker_positions = speaker_positions + 1
        return list(range(1, speaker_positions))

    def ballots_per_debate(self, stage):
        """Returns the 'ballots per debate' setting for the stage of the
        tournament given. Callers can use this to avoid querying the round's
        tournament repeatedly."""
        if stage == Round.Stage.PRELIMINARY:
            return self.pref('ballots_per_debate_prelim')
        elif stage == Round.Stage.ELIMINATION:
            return self.pref('ballots_per_debate_elim')
        else:
            raise ValueError("Unrecognized stage: %r" % (stage,))

    def integer_scores(self, stage):
        """Returns True if all total speaker scores will be integers, at least
        according to tournament preferences. Callers should still check that
        the value in question is in fact an integer before casting."""
        if self.ballots_per_debate(stage) == 'per-adj':
            return False
        if not self.pref('score_step').as_integer_ratio()[1] == 1:
            return False
        if (self.pref('reply_scores_enabled') and
                not self.pref('reply_score_step').as_integer_ratio()[1] == 1):
            return False
        return True

    # --------------------------------------------------------------------------
    # Permalinks
    # --------------------------------------------------------------------------

    def get_absolute_url(self):
        return reverse('tournament-admin-home', kwargs={'tournament_slug': self.slug})

    def get_public_url(self):
        return reverse('tournament-public-index', kwargs={'tournament_slug': self.slug})

    def get_subdomain_url(self, path='/'):
        """Return the full subdomain URL for this tournament, or None if disabled."""
        from utils.middleware import get_subdomain_url
        return get_subdomain_url(self.slug, path)

    @property
    def view_url(self):
        """Return the best public URL for viewing this tournament.

        Uses subdomain URL when subdomain routing is enabled and the slug is
        DNS-safe, otherwise falls back to the path-based public URL.
        ``get_subdomain_url`` already returns ``None`` for DNS-unsafe slugs,
        so a simple truthiness check is sufficient.
        """
        subdomain_url = self.get_subdomain_url()
        if subdomain_url:
            return subdomain_url
        return self.get_public_url()

    @property
    def is_subdomain_safe(self):
        """Check if this tournament's slug is safe for use as a DNS subdomain."""
        return bool(self.slug) and bool(_DNS_LABEL_RE.match(self.slug.lower())) and '_' not in self.slug

    # --------------------------------------------------------------------------
    # Convenience querysets
    # --------------------------------------------------------------------------

    @property
    def relevant_adjudicators(self):
        """Convenience property for retrieving adjudicators relevant to the tournament.
        Returns a QuerySet."""
        return self.adjudicator_set.all()

    @property
    def relevant_venues(self):
        """Convenience property for retrieving venues relevant to the tournament.
        Returns a QuerySet."""
        return self.venue_set.all()

    @property
    def participants(self):
        """Convenience function for retrieving all participants. Returns a QuerySet."""
        return Person.objects.filter(Q(adjudicator__tournament=self) | Q(speaker__team__tournament=self))

    def prelim_rounds(self, before=None, until=None):
        """Convenience function for retrieving preliminary rounds. Returns a QuerySet."""
        qs = self.round_set.filter(stage=Round.Stage.PRELIMINARY)
        if until:
            qs = qs.filter(seq__lte=until.seq)
        if before:
            qs = qs.filter(seq__lt=before.seq)
        return qs

    def break_rounds(self):
        """Convenience function for retrieving break rounds. Returns a QuerySet."""
        return self.round_set.filter(stage=Round.Stage.ELIMINATION)

    def rounds_for_nav(self):
        """Returns a Round QuerySet suitable for the admin nav bar.
        This annotates the QuerySet with information used to determine bubble
        colours in the admin nav bar."""

        rounds = self.round_set.order_by('-stage', 'seq').annotate(
            Count('motion'), Count('debate'),
        ).select_related('break_category')
        categories_where_current_found = []
        prelim_current_found = False

        # Do this in bulk for performance. This should be kept consistent with
        # Round.is_current and Tournament.current_rounds.
        for r in rounds:
            if r.completed or prelim_current_found:
                r._is_current = False
            elif not r.is_break_round:
                r._is_current = True
                prelim_current_found = True
            elif r.debate__count > 0 and r.break_category not in categories_where_current_found:
                categories_where_current_found.append(r.break_category)
                r._is_current = True
            else:
                r._is_current = False

        return rounds

    @cached_property
    def adj_feedback_questions(self):
        from adjfeedback.models import AdjudicatorFeedbackQuestion
        return AdjudicatorFeedbackQuestion.objects.filter(tournament=self).order_by("seq")

    def break_categories_nongeneral(self):
        return self.breakcategory_set.exclude(is_general=True)

    # --------------------------------------------------------------------------
    # Cached
    # --------------------------------------------------------------------------

    @cached_property
    def rounds_with_released_results(self):
        if self.pref('all_results_released'):
            return self.round_set.all()
        else:
            return self.round_set.filter(completed=True, silent=False)

    @cached_property
    def current_round(self):
        current = self.round_set.filter(completed=False).order_by('seq').first()
        if current is None:
            return self.round_set.order_by('seq').last()
        return current

    @cached_property
    def current_rounds(self):
        """List of all current rounds with existent draws. If a preliminary
        round is the earliest non-completed round, then that's the only current
        round. If all preliminary rounds are completed, then the earliest
        non-completed round with an existent draw in each category is a current
        round, and they're listed in the `seq` order of the break categories.

        This should be kept consistent with Tournament.rounds_for_nav and
        Round.is_current."""

        # For something this complicated it's easier just to get the entire
        # round set from the database, and process it in Python.
        rounds = getattr(self, 'current_round_set',
            self.round_set.filter(completed=False).annotate(Count('debate')).order_by('seq'))
        current_elim_rounds = {}
        for r in rounds:
            if not r.is_break_round:
                return [r]  # short-circuit everything else
            elif r.debate__count > 0:
                current_elim_rounds.setdefault(r.break_category_id, r)
        return [
            current_elim_rounds.get(category.pk)
            for category in self.breakcategory_set.order_by('seq')  # Order by break, then seq
            if category.pk in current_elim_rounds
        ]

    @cached_property
    def billable_teams(self):
        return self.team_set.count()

    @cached_property
    def public_draws_available(self):
        """Returns True if draws are available for public viewing. Used in
        public navigation menus."""
        return any(r.draw_public for r in self.current_rounds)


class RoundManager(LookupByNameFieldsMixin, models.Manager):
    use_for_related_fields = True
    name_fields = ['name', 'abbreviation']

    def get_queryset(self):
        return super().get_queryset().select_related('tournament').order_by('seq')


class Round(models.Model):

    class DrawType(models.TextChoices):
        RANDOM = 'R', _('Random')
        MANUAL = 'M', _('Manual')
        ROUNDROBIN = 'D', _('Round-robin')
        POWERPAIRED = 'P', _('Power-paired')
        ELIMINATION = 'E', _('Elimination')
        SEEDED = 'S', _('Seeded')

    class Stage(models.TextChoices):
        PRELIMINARY = 'P', _('Preliminary')
        ELIMINATION = 'E', _('Elimination')

    class Status(models.TextChoices):
        NONE = 'N', _('None')
        DRAFT = 'D', _('Draft')
        CONFIRMED = 'C', _('Confirmed')
        RELEASED = 'R', _('Released')

    objects = RoundManager()

    tournament = models.ForeignKey(Tournament, models.CASCADE, verbose_name=_("tournament"))
    seq = models.PositiveIntegerField(verbose_name=_("sequence number"),
        help_text=_("A number that determines the order of the round, should count consecutively from 1 for the first round"))
    completed = models.BooleanField(default=False,
        db_index=True,
        verbose_name=_("completed"),
        help_text=_("True if the round is over, which normally means all results have been entered and confirmed"))

    name = models.CharField(max_length=40, verbose_name=_("name"), help_text=_("e.g. \"Round 1\""))
    abbreviation = models.CharField(max_length=10, verbose_name=_("abbreviation"), help_text=_("e.g. \"R1\""))
    stage = models.CharField(max_length=1, choices=Stage.choices, default=Stage.PRELIMINARY,
        db_index=True,
        verbose_name=_("stage"),
        help_text=_("Preliminary = inrounds, elimination = outrounds"))
    draw_type = models.CharField(max_length=1, choices=DrawType.choices,
        verbose_name=_("draw type"),
        help_text=_("Which draw method to use"))
    # cascade to avoid break rounds without break categories
    break_category = models.ForeignKey('breakqual.BreakCategory', models.CASCADE, blank=True, null=True,
        verbose_name=_("break category"),
        help_text=_("If elimination round, which break category"))

    draw_status = models.CharField(max_length=1, choices=Status.choices, default=Status.NONE,
        verbose_name=_("draw status"),
        help_text=_("The status of this round's draw"))

    feedback_weight = models.FloatField(default=0,
        verbose_name=_("feedback weight"),
        # Translator: xgettext:no-python-format
        help_text=_("The extent to which each adjudicator's overall score depends on feedback vs their base score. At 0, it is 100% drawn from their base score, at 1 it is 100% drawn from feedback."))
    silent = models.BooleanField(default=False,
        # Translators: A silent round is a round for which results are not disclosed once the round is over.
        verbose_name=_("silent"),
        help_text=_("If marked silent, information about this round (such as its results) will not be shown publicly."))
    draw_teams_only = models.BooleanField(default=False,
        verbose_name=_("draw released to participants only"),
        help_text=_("When the draw is released, keep it off the public pages: only participants see it, "
                    "through their private URLs and the messages sent to them."))
    motions_released = models.BooleanField(default=False,
        verbose_name=_("motions released"),
        help_text=_("Whether motions will appear on the public website, assuming that feature is turned on"))
    starts_at = models.DateTimeField(verbose_name=_("starts at"), blank=True, null=True)

    weight = models.IntegerField(default=1,
        verbose_name=_("weight"),
        help_text=_("A factor for the points received in the round. For example, if 2, all points are doubled."))

    class Meta:
        constraints = [UniqueConstraint(fields=['tournament', 'seq'])]
        verbose_name = _('round')
        verbose_name_plural = _('rounds')
        ordering = ['tournament', 'seq']

    def __str__(self):
        return "[%s] %s" % (self.tournament, self.name)

    def clean(self):
        errors = {
            'break_category': [],
        }

        # Draw type must be consistent with stage
        if (self.stage == Round.Stage.ELIMINATION) != (self.draw_type == Round.DrawType.ELIMINATION):
            errors['draw_type'] = [ValidationError(_("The \"Elimination\" draw type is only for elimination rounds, where it is mandatory."))]

        # Break rounds must have a break category
        if (self.stage == Round.Stage.ELIMINATION) == (self.break_category is None):
            errors['break_category'].append(ValidationError(_("An elimination round must have a break category and preliminary round must not.")))

        if self.break_category and self.break_category.tournament_id != self.tournament_id:
            errors['break_category'].append(ValidationError(_("Break category must be for the same tournament.")))

        if any(len(v) > 0 for v in errors.values()):
            raise ValidationError({k: v for k, v in errors.items() if len(v) > 0})

    # --------------------------------------------------------------------------
    # Checks for potential errors
    # --------------------------------------------------------------------------

    @cached_property
    def duplicate_panellists(self):
        """Returns a QuerySet of adjudicators who are allocated twice in the round."""
        from participants.models import Adjudicator
        return Adjudicator.objects.filter(debateadjudicator__debate__round=self).annotate(
                Count('debateadjudicator')).filter(debateadjudicator__count__gt=1)

    @cached_property
    def duplicate_venues(self):
        """Returns a QuerySet of venues that are allocated twice in the round."""
        from venues.models import Venue
        return Venue.objects.filter(debate__round=self).annotate(Count('debate')).filter(
                debate__count__gt=1)

    @cached_property
    def duplicate_team_names(self):
        """Returns a list of names of those teams allocated twice in the round."""
        from participants.models import Team
        return Team.objects.filter(debateteam__debate__round=self).annotate(
            Count('debateteam')).filter(debateteam__count__gt=1).values_list('short_name', flat=True)

    @cached_property
    def num_debates_without_chair(self):
        """Returns the number of debates in the round that lack a chair, or have
        more than one chair."""
        from adjallocation.models import DebateAdjudicator
        debates_in_round = self.debate_set.exclude(debateteam__side=DebateSide.BYE.value).count()
        debates_with_one_chair = self.debate_set.filter(debateadjudicator__type=DebateAdjudicator.TYPE_CHAIR).annotate(
                num_chairs=Count('debateadjudicator')).filter(num_chairs=1).count()
        return debates_in_round - debates_with_one_chair

    @cached_property
    def num_debates_with_even_panel(self):
        """Returns the number of debates in the round, in which there are a
        positive and even number of voting judges."""
        from adjallocation.models import DebateAdjudicator
        debateadj_filter = ~Q(debateadjudicator__type=DebateAdjudicator.TYPE_TRAINEE)
        debates_with_even_panel = self.debate_set.annotate(
            panellists=Count('debateadjudicator', filter=debateadj_filter),
            odd_panellists=Count('debateadjudicator', filter=debateadj_filter) % 2,
        ).filter(panellists__gt=0, odd_panellists=0).count()
        return debates_with_even_panel

    @cached_property
    def num_debates_without_venue(self):
        return self.debate_set.filter(venue__isnull=True).exclude(debateteam__side=DebateSide.BYE.value).count()

    @cached_property
    def num_debates_with_sides_unconfirmed(self):
        return self.debate_set.filter(sides_confirmed=False).count()

    @cached_property
    def unavailable_adjudicators_allocated(self):
        """Returns the number of adjudicators who are allocated but not available."""
        from participants.models import Adjudicator
        return Adjudicator.objects.filter(debateadjudicator__debate__round=self).exclude(
            round_availabilities__round=self)

    @cached_property
    def num_available_adjudicators_not_allocated(self):
        """Returns the number of adjudicators who are available but not allocated."""
        from participants.models import Adjudicator
        return Adjudicator.objects.exclude(debateadjudicator__debate__round=self).filter(
            round_availabilities__round=self).count()

    # --------------------------------------------------------------------------
    # Draw retrieval methods
    # --------------------------------------------------------------------------

    def debate_set_with_prefetches(self, filter_args=[], filter_kwargs={}, ordering=(F('venue__name').asc(nulls_last=True),),
            teams=True, adjudicators=True, speakers=True, wins=False,
            results=False, venues=True, institutions=False, check_ins=False, iron=False):
        """Returns the debate set, with aff_team and neg_team populated.
        This is basically a prefetch-like operation, except that it also figures
        out which team is on which side, and sets attributes accordingly."""
        from adjallocation.models import DebateAdjudicator
        from draw.models import DebateTeam
        from participants.models import Speaker
        from results.prefetch import populate_confirmed_ballots, populate_wins, populate_checkins

        debates = self.debate_set.filter(*filter_args, **filter_kwargs)
        if results:
            debates = debates.prefetch_related('ballotsubmission_set',
                'ballotsubmission_set__submitter', 'ballotsubmission_set__participant_submitter')
        if adjudicators:
            debates = debates.prefetch_related(
                Prefetch('debateadjudicator_set',
                    queryset=DebateAdjudicator.objects.select_related('adjudicator__institution')),
            )
        if venues:
            debates = debates.select_related('venue').prefetch_related('venue__venuecategory_set')
        if check_ins:
            debates = debates.select_related('checkin_identifier')

        if teams or wins or institutions or speakers or iron:
            debateteam_prefetch_queryset = DebateTeam.objects.select_related('team')
            if institutions:
                debateteam_prefetch_queryset = debateteam_prefetch_queryset.select_related('team__institution')
            if speakers:
                debateteam_prefetch_queryset = debateteam_prefetch_queryset.prefetch_related(
                    Prefetch('team__speaker_set', queryset=Speaker.objects.order_by('name')))
            if iron:
                debateteam_prefetch_queryset = debateteam_prefetch_queryset.annotate(
                    iron=Count('teamscore', filter=Q(
                        teamscore__has_ghost=True,
                        teamscore__ballot_submission__confirmed=True,
                    ), distinct=True),
                    iron_prev=Count('team__debateteam__teamscore', filter=Q(
                        team__debateteam__teamscore__has_ghost=True,
                        team__debateteam__teamscore__ballot_submission__confirmed=True,
                        team__debateteam__debate__round=self.prev,
                    ), distinct=True),
                )

            debates = debates.prefetch_related(
                Prefetch('debateteam_set', queryset=debateteam_prefetch_queryset))

        if ordering:
            debates = debates.order_by(*ordering)

        # These functions populate relevant attributes of each debate, operating in-place
        if results:
            populate_confirmed_ballots(debates, motions=True, results=True)
        if wins:
            populate_wins(debates)
        if check_ins:
            populate_checkins(debates, self.tournament)

        return debates

    # --------------------------------------------------------------------------
    # Convenience querysets
    # --------------------------------------------------------------------------

    @property
    def active_teams(self):
        return self.tournament.team_set.filter(round_availabilities__round=self)

    @property
    def active_adjudicators(self):
        return self.tournament.relevant_adjudicators.filter(round_availabilities__round=self)

    @property
    def active_venues(self):
        return self.tournament.relevant_venues.filter(round_availabilities__round=self)

    def unused_venues(self):
        return self.active_venues.exclude(debate__round=self)

    def unused_adjudicators(self):
        return self.active_adjudicators.exclude(debateadjudicator__debate__round=self)

    def unused_teams(self):
        return self.active_teams.exclude(debateteam__debate__round=self)

    # --------------------------------------------------------------------------
    # Other convenience properties
    # --------------------------------------------------------------------------

    def _rounds_in_same_sequence(self):
        rounds = self.tournament.round_set.all()
        if self.is_break_round:
            rounds = rounds.filter(Q(stage=Round.Stage.PRELIMINARY) | Q(break_category=self.break_category))
        return rounds

    @cached_property
    def prev(self):
        """Returns the round that comes before this round. If this is a break
        round, then it returns the latest preceding round that is either in the
        same break category or is a preliminary round."""
        return self._rounds_in_same_sequence().filter(seq__lt=self.seq).order_by('seq').last()

    @cached_property
    def next(self):
        """Returns the round that comes after this round. If this is a break
        round, then it returns the next round that is either in the same break
        category or is a preliminary round."""
        return self._rounds_in_same_sequence().filter(seq__gt=self.seq).order_by('seq').first()

    @cached_property
    def is_last(self):
        """Returns a boolean if no next round in the sequence exists."""
        return not self._rounds_in_same_sequence().filter(seq__gt=self.seq).exists()

    @cached_property
    def is_break_round(self):
        return self.stage == self.Stage.ELIMINATION

    @property
    def is_current(self):
        """Returns True if this round is a current round."""
        # For performance, self._is_current may be set by Tournament.rounds_for_nav,
        # which should be kept consistent with this implementation.
        # This should also be kept consistent with Tournament.current_rounds.
        if not hasattr(self, '_is_current'):
            if self.completed:
                self._is_current = False
            elif self._rounds_in_same_sequence().filter(seq__lt=self.seq, completed=False).exists():
                self._is_current = False
            elif self.is_break_round and not self.debate_set.exists():
                self._is_current = False
            else:
                self._is_current = True
        return self._is_current

    @property
    def draw_public(self):
        """Released to everyone, as opposed to released to participants only."""
        return self.draw_status == Round.Status.RELEASED and not self.draw_teams_only

    @property
    def motions_good_for_public(self):
        return self.motions_released or not self.motion_set.exists()

    @property
    def ballots_per_debate(self):
        return self.tournament.ballots_per_debate(self.stage)


class ScheduleEvent(models.Model):

    class Types(models.TextChoices):
        CHECK_IN = 'C', _("Check-in")
        BRIEFING = 'I', _("Briefing")
        DRAW = 'T', _("Draw/motion announcement")
        PREP = 'P', _("Preparation time")
        DEBATE = 'D', _("Debate")
        ADJUDICATION = 'J', _("Adjudication")
        REST = 'R', _("Meal/break")
        BREAK = 'B', _("Break announcement")
        AWARDS = 'A', _("Award ceremony")
        OTHER = 'O', _("Other")

    tournament = models.ForeignKey(Tournament, models.CASCADE, verbose_name=_("tournament"),
                                   help_text=_("The tournament the event takes place in"))
    title = models.CharField(max_length=100, verbose_name=_("title"), help_text=_("e.g. \"Lunch\""))
    type = models.CharField(max_length=1, choices=Types.choices, default=Types.OTHER, verbose_name=_("event type"),
                            help_text=_("What sort of event this is, use \"Other\" if the type is not available"))

    start_time = models.DateTimeField(verbose_name=_("start time"),
                                      help_text=_("The time the event starts"))
    end_time = models.DateTimeField(blank=True, null=True, verbose_name=_("end time"),
                                    help_text=_("The time at which the event ends, may be empty"))

    round = models.ForeignKey(Round, models.PROTECT, blank=True, null=True, verbose_name=_("round"),
                              help_text=_("If the event belongs to a specific round, which round"))

    class Meta:
        verbose_name = _('schedule event')
        verbose_name_plural = _('schedule events')
        ordering = ['tournament', 'start_time']


class TournamentMetadata(models.Model):
    """Optional business metadata for tournament lifecycle and scheduling.

    This augments core Tabbycat tournament fields without replacing them.
    """

    class Visibility(models.TextChoices):
        PRIVATE = 'private', _("Private")
        ORGANIZATION = 'organization', _("Organization")
        PUBLIC = 'public', _("Public")

    class RegistrationType(models.TextChoices):
        OPEN = 'open', _("Open")
        INVITE_ONLY = 'invite_only', _("Invite-only")
        APPROVAL = 'approval', _("Approval required")

    class Status(models.TextChoices):
        DRAFT = 'draft', _("Draft")
        REGISTRATION_OPEN = 'registration_open', _("Registration Open")
        REGISTRATION_CLOSED = 'registration_closed', _("Registration Closed")
        IN_PROGRESS = 'in_progress', _("In Progress")
        COMPLETED = 'completed', _("Completed")
        ARCHIVED = 'archived', _("Archived")

    tournament = models.OneToOneField(
        Tournament,
        on_delete=models.CASCADE,
        related_name='metadata',
        verbose_name=_("tournament"),
    )
    event_start_date = models.DateField(null=True, blank=True, verbose_name=_("event start date"))
    event_end_date = models.DateField(null=True, blank=True, verbose_name=_("event end date"))
    registration_open = models.DateTimeField(null=True, blank=True, verbose_name=_("registration open"))
    registration_close = models.DateTimeField(null=True, blank=True, verbose_name=_("registration close"))
    event_format = models.CharField(max_length=100, blank=True, default='', verbose_name=_("format"))
    venue = models.CharField(max_length=200, blank=True, default='', verbose_name=_("venue"))
    visibility = models.CharField(
        max_length=20,
        choices=Visibility.choices,
        default=Visibility.ORGANIZATION,
        verbose_name=_("visibility"),
    )
    registration_type = models.CharField(
        max_length=20,
        choices=RegistrationType.choices,
        default=RegistrationType.OPEN,
        verbose_name=_("registration type"),
    )
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.DRAFT,
        verbose_name=_("status"),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("created at"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=_("updated at"))

    class Meta:
        verbose_name = _("tournament metadata")
        verbose_name_plural = _("tournament metadata")

    def clean(self):
        super().clean()
        if self.event_start_date and self.event_end_date and self.event_end_date < self.event_start_date:
            raise ValidationError({
                'event_end_date': _("Event end date must be on or after event start date."),
            })
        if self.registration_open and self.registration_close and self.registration_close < self.registration_open:
            raise ValidationError({
                'registration_close': _("Registration close must be after registration open."),
            })

    def __str__(self):
        return f"Metadata({self.tournament.slug})"


class TournamentStaffMembership(models.Model):
    """Tournament-scoped staff assignment with explicit role."""

    class Role(models.TextChoices):
        TAB_DIRECTOR = 'tab_director', _("Tab Director")
        ASSISTANT_TAB = 'assistant_tab', _("Assistant Tab")
        EQUITY = 'equity', _("Equity")
        CONVENOR = 'convenor', _("Convenor")
        OBSERVER = 'observer', _("Observer")

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name='staff_memberships',
        verbose_name=_("tournament"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tournament_staff_memberships',
        verbose_name=_("user"),
    )
    role = models.CharField(max_length=30, choices=Role.choices, verbose_name=_("role"))
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_tournament_staff_memberships',
        verbose_name=_("invited by"),
    )
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=_("accepted at"))
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("created at"))

    class Meta:
        verbose_name = _("tournament staff membership")
        verbose_name_plural = _("tournament staff memberships")
        constraints = [
            UniqueConstraint(fields=['tournament', 'user', 'role']),
        ]
        indexes = [
            models.Index(fields=['tournament', 'role']),
        ]

    def __str__(self):
        return f"{self.user} @ {self.tournament} ({self.get_role_display()})"


class TournamentStaffInvitation(models.Model):
    """Single-use invitation for tournament staff access."""

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name='staff_invitations',
        verbose_name=_("tournament"),
    )
    email = models.EmailField(verbose_name=_("email"))
    role = models.CharField(
        max_length=30,
        choices=TournamentStaffMembership.Role.choices,
        verbose_name=_("role"),
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, verbose_name=_("token"))
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_tournament_staff_invitations',
        verbose_name=_("invited by"),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("created at"))
    expires_at = models.DateTimeField(verbose_name=_("expires at"))
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=_("accepted at"))
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='accepted_tournament_staff_invitations',
        verbose_name=_("accepted by"),
    )

    class Meta:
        verbose_name = _("tournament staff invitation")
        verbose_name_plural = _("tournament staff invitations")
        indexes = [
            models.Index(fields=['tournament', 'accepted_at']),
            models.Index(fields=['email', 'tournament']),
        ]

    def save(self, *args, **kwargs):
        if not self.pk and not self.expires_at:
            self.expires_at = timezone.now() + datetime.timedelta(days=7)
        super().save(*args, **kwargs)

    @property
    def is_expired(self):
        return timezone.now() > self.expires_at

    @property
    def is_accepted(self):
        return self.accepted_at is not None

    @property
    def is_valid(self):
        return not self.is_expired and not self.is_accepted

    def __str__(self):
        return f"Invite {self.email} -> {self.tournament} ({self.get_role_display()})"


class TournamentAuditLog(models.Model):
    """Audit trail for tournament-level operational changes."""

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name='audit_logs',
        verbose_name=_("tournament"),
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tournament_audit_logs',
        verbose_name=_("actor"),
    )
    action = models.CharField(max_length=120, verbose_name=_("action"))
    entity_type = models.CharField(max_length=120, verbose_name=_("entity type"))
    entity_id = models.CharField(max_length=120, blank=True, default='', verbose_name=_("entity id"))
    old_value = models.JSONField(blank=True, default=dict, verbose_name=_("old value"))
    new_value = models.JSONField(blank=True, default=dict, verbose_name=_("new value"))
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name=_("created at"))

    class Meta:
        verbose_name = _("tournament audit log")
        verbose_name_plural = _("tournament audit logs")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tournament', 'created_at']),
            models.Index(fields=['entity_type', 'entity_id']),
        ]

    def __str__(self):
        return f"{self.tournament.slug}: {self.action}"


class DemoTournamentLog(models.Model):
    """One row per demo tournament a user has ever created.

    The lifetime demo allowance is counted from this table rather than from
    ``Tournament``, because demo tournaments delete themselves within hours. A
    count of surviving demos resets every afternoon and could never enforce a
    limit that is supposed to last forever — the whole point of this table is
    that the row outlives the thing it records.

    ``tournament`` is nulled out when the demo is reaped, so a row here is a
    permanent record of an allowance being spent, not a foreign key that has to
    stay valid.

    To grant somebody more demos (support, a genuine mistake, a workshop),
    delete their rows here. That is the intended and only mechanism.
    """

    user = models.ForeignKey(
        'auth.User', on_delete=models.CASCADE,
        related_name='demo_tournament_logs',
        verbose_name=_("user"),
    )
    tournament = models.ForeignKey(
        'tournaments.Tournament', null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='demo_log_entries',
        verbose_name=_("tournament"),
        help_text=_("Cleared when the demo is deleted; the row itself remains."),
    )
    slug = models.CharField(max_length=100, blank=True, default='',
        verbose_name=_("slug"),
        help_text=_("The demo's slug, kept after the tournament is deleted."))
    created_at = models.DateTimeField(auto_now_add=True, db_index=True,
        verbose_name=_("created at"))

    class Meta:
        verbose_name = _("demo tournament log")
        verbose_name_plural = _("demo tournament logs")
        ordering = ['-created_at']
        indexes = [
            # The allowance check is a `count()` by user on every demo creation.
            # Named explicitly so the migration and the model agree — an
            # auto-generated name embeds a hash and drifts against a
            # hand-written migration.
            models.Index(fields=['user', 'created_at'],
                         name='tournaments_demolog_user_idx'),
        ]

    def __str__(self):
        return f"{self.user_id}: {self.slug or '(deleted)'}"

    @classmethod
    def lifetime_count(cls, user):
        """How many demos this user has ever created."""
        if user is None or not getattr(user, 'is_authenticated', False):
            return 0
        return cls.objects.filter(user=user).count()
