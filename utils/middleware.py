import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import DisallowedHost, PermissionDenied
from django.http import Http404, HttpResponseNotFound, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string

from tournaments.models import Round, Tournament

logger = logging.getLogger(__name__)


def unknown_subdomain_response(request, label, base_domain, fallback_title='Tournament not found'):
    """What a subdomain with no tournament (usually a deleted one, often an
    expired demo) serves: 410 Gone with noindex, so search engines drop its old
    URLs quickly instead of retrying a 404 for months, and a valid robots.txt
    so crawling it doesn't log a robots error."""
    from django.http import HttpResponse
    if request.path == '/robots.txt':
        return HttpResponse("User-agent: *\nAllow: /\n", content_type='text/plain')
    try:
        html = render_to_string('errors/subdomain_404.html', {'subdomain': label, 'base_domain': base_domain})
    except Exception:
        html = (f'<h1>{fallback_title}</h1><p>No tournament exists at <strong>{label}.{base_domain}</strong>.</p>'
                f'<p><a href="https://{base_domain}/">Go to NekoTab home</a></p>')
    response = HttpResponse(html, status=410)
    response['X-Robots-Tag'] = 'noindex'
    return response

# Compiled once; matches RFC-952/1123-compliant DNS labels.
_DNS_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$')


def is_slug_dns_safe(slug):
    """Return True if *slug* can be used as a DNS subdomain label.

    Rules: lowercase alphanumeric + hyphens, no underscores, must start and
    end with an alphanumeric character.  Single-char slugs like ``a`` are fine.
    """
    if not slug:
        return False
    return '_' not in slug and bool(_DNS_LABEL_RE.match(slug.lower()))


def _is_base_domain(host, base_domain):
    """Return True if *host* is the bare base domain (no subdomain)."""
    return host == base_domain or host == f'www.{base_domain}'


class DebateMiddleware:

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if 'tournament_slug' not in view_kwargs:
            return None
        if request.path.split('/')[1] == 'api':
            return None

        slug = view_kwargs['tournament_slug']
        base_domain = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')

        try:
            host = request.get_host().split(':')[0].lower()
        except Exception:
            host = ''

        # Safety net: if /motions/ is resolved by the tournament catch-all,
        # serve the global Motion Bank page directly on the apex domain.
        if (
            slug.lower() == 'motions'
            and request.path_info.rstrip('/') == '/motions'
            and base_domain
            and _is_base_domain(host, base_domain)
        ):
            from motionbank.views import MotionsPageView
            return MotionsPageView.as_view()(request)

        # ------------------------------------------------------------------
        # Resolve and cache the tournament object
        #
        # This MUST happen before the subdomain redirect below. Any top-level
        # path that matches no real route falls through to the tournament
        # catch-all, so `slug` here is frequently not a tournament at all —
        # /tools/, /docs/, /dashboard/, /profile/ and friends all land here.
        # Redirecting those to <slug>.nekotab.com sends visitors to a
        # subdomain that does not exist, and because the hop is a *permanent*
        # redirect their browser caches the dead destination indefinitely.
        # Resolve first; only a tournament that genuinely exists earns a
        # redirect. Everything else falls through to the branded 404 below.
        # ------------------------------------------------------------------
        cached_key = "%s_%s" % (slug, 'object')
        cached_tournament = cache.get(cached_key)

        if cached_tournament:
            request.tournament = cached_tournament
        else:
            tournament = self._resolve_tournament(slug, request)
            if tournament is None:
                return self._tournament_not_found_response(slug, request)
            request.tournament = tournament
            cache.set(cached_key, tournament, 3600)

        # ------------------------------------------------------------------
        # Rule: Redirect path-based access → subdomain  (exactly ONE hop)
        #
        # Conditions that MUST ALL be true:
        #   1. Subdomain routing is globally enabled
        #   2. The slug is DNS-safe
        #   3. The request is on the bare base domain (not already a subdomain)
        #   4. The client issued a safe method (GET / HEAD)
        #   5. SubdomainTournamentMiddleware did NOT already tag this request
        #      (i.e. we are not inside a rewritten subdomain request)
        #   6. The slug resolved to a real tournament (guaranteed above)
        # ------------------------------------------------------------------
        subdomain_on = getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False)
        already_subdomain = getattr(request, 'subdomain_tournament', None)

        if (subdomain_on and base_domain
                and not already_subdomain
                and request.method in ('GET', 'HEAD')
                and is_slug_dns_safe(slug)):
            # Extra guard: only redirect if we are truly on the base domain.
            # Behind a proxy the Host header should be preserved.
            if _is_base_domain(host, base_domain):
                full_path = request.get_full_path()
                slug_prefix = f'/{slug}/'
                if full_path.startswith(slug_prefix):
                    clean_path = '/' + full_path[len(slug_prefix):]
                elif full_path == f'/{slug}':
                    clean_path = '/'
                else:
                    clean_path = full_path
                target = f'https://{slug.lower()}.{base_domain}{clean_path}'
                logger.debug("DebateMiddleware: redirecting %s → %s", request.path, target)
                return HttpResponsePermanentRedirect(target)

        # ------------------------------------------------------------------
        # Cross-tenant isolation: if this request is on an org subdomain,
        # the tournament must belong to that organization.
        # ------------------------------------------------------------------
        tenant_org = getattr(request, 'tenant_organization', None)
        tournament_org_id = getattr(request.tournament, 'organization_id', None)
        if tenant_org and tournament_org_id is not None and tournament_org_id != tenant_org.pk:
            return self._tournament_not_found_response(slug, request)

        # ------------------------------------------------------------------
        # Visibility gate – only applied to PRIVATE routes (admin/assistant)
        #
        # Public routes are open to everyone (including anonymous users) as
        # long as the tournament exists.  View-level mixins like
        # ``PublicTournamentPageMixin`` handle per-page enable/disable via
        # tournament preferences.
        #
        # ``is_listed`` controls whether a tournament appears in global
        # lists/showcase and the tournament switcher – it does NOT block
        # direct access to the tournament's own public pages.
        # ------------------------------------------------------------------
        if self._is_private_route(request, slug):
            user = getattr(request, 'user', None)
            if not self._user_has_tournament_access(request.tournament, user):
                return self._tournament_not_found_response(slug, request)

        # ------------------------------------------------------------------
        # Resolve round (if present)
        # ------------------------------------------------------------------
        if 'round_seq' in view_kwargs:
            round_key = "%s_%s_%s" % (slug, view_kwargs['round_seq'], 'object')
            cached_round = cache.get(round_key)
            if cached_round:
                request.round = cached_round
            else:
                request.round = get_object_or_404(
                    Round, tournament=request.tournament,
                    seq=view_kwargs['round_seq'])
                cache.set(round_key, request.round, 3600)

        return None

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _is_private_route(request, tournament_slug):
        """Return True if the request targets an admin/assistant (private) route.

        Classification uses the tournament-relative URL path:
        - ``admin/…``  → PRIVATE
        - ``assistant/…`` → PRIVATE
        - everything else → PUBLIC (view-level mixins handle per-page prefs)

        Falls back to ``request.resolver_match.url_name`` / namespace hints
        when available, but the path-prefix check is authoritative because
        `process_view` is only reached after URL resolution succeeds.
        """
        path = request.path_info
        # Strip the tournament slug prefix to get the relative path
        prefix = f'/{tournament_slug}/'
        if path.lower().startswith(prefix.lower()):
            relative = path[len(prefix):]
        else:
            relative = path.lstrip('/')

        PRIVATE_PREFIXES = ('admin/', 'assistant/')
        # Exact match for bare admin or assistant (no trailing content)
        if relative in ('admin', 'assistant'):
            return True
        return relative.startswith(PRIVATE_PREFIXES)

    @staticmethod
    def _user_has_tournament_access(tournament, user):
        """Return True if *user* has admin/assistant-level access to
        *tournament*.

        This is used exclusively for private (admin/assistant) routes.
        Public pages are accessible without this check.
        """
        if user is None or not getattr(user, 'is_authenticated', False):
            return False
        if user.is_superuser:
            return True
        # Owner check via the tournament field
        if hasattr(tournament, 'owner_id') and tournament.owner_id == user.pk:
            return True
        # Organization membership check (org OWNER/ADMIN/MEMBER → access)
        if hasattr(tournament, 'organization_id') and tournament.organization_id:
            from organizations.models import OrganizationMembership
            if OrganizationMembership.objects.filter(
                organization_id=tournament.organization_id,
                user=user,
                role__in=[
                    OrganizationMembership.Role.CREATOR,
                    OrganizationMembership.Role.OWNER,      # legacy alias for creator
                    OrganizationMembership.Role.ADMIN,
                    OrganizationMembership.Role.MODERATOR,
                    OrganizationMembership.Role.TABMASTER,  # legacy alias for moderator
                    OrganizationMembership.Role.EDITOR,
                    OrganizationMembership.Role.MEMBER,
                ],
            ).exists():
                return True
        # Permission or membership check
        from users.models import Membership, UserPermission  # noqa: E402
        if UserPermission.objects.filter(user=user, tournament=tournament).exists():
            return True
        if Membership.objects.filter(user=user, group__tournament=tournament).exists():
            return True
        from tournaments.models import TournamentStaffMembership  # noqa: E402
        if TournamentStaffMembership.objects.filter(user=user, tournament=tournament).exists():
            return True
        return False

    @staticmethod
    def _resolve_tournament(slug, request):
        """Try exact match, then case-insensitive fallback.  Returns
        Tournament or None."""
        try:
            return Tournament.objects.get(slug=slug)
        except Tournament.DoesNotExist:
            pass

        # Case-insensitive fallback (covers subdomain-lowered hostnames)
        try:
            tournament = Tournament.objects.get(slug__iexact=slug)
            logger.info("DebateMiddleware: case-insensitive fallback "
                        "'%s' → '%s'", slug, tournament.slug)
            return tournament
        except (Tournament.DoesNotExist, Tournament.MultipleObjectsReturned):
            pass

        logger.warning(
            "Tournament not found: slug=%s, path=%s, user=%s, ip=%s, referer=%s",
            slug, request.path,
            getattr(request.user, 'username', 'anonymous'),
            request.META.get('REMOTE_ADDR', 'unknown'),
            request.META.get('HTTP_REFERER', 'none'),
        )
        return None

    @staticmethod
    def _tournament_not_found_response(slug, request):
        try:
            html = render_to_string('errors/tournament_not_found.html', {
                'slug': slug, 'request': request,
            })
            return HttpResponseNotFound(html)
        except Exception:
            raise Http404(f"Tournament '{slug}' does not exist.")


def get_subdomain_url(tournament_slug, path='/', scheme='https'):
    """Build a full subdomain URL for a tournament.

    Returns the URL string, or ``None`` when subdomain routing is disabled
    **or the slug is not DNS-safe**.
    """
    if not getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False):
        return None
    base_domain = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
    if not base_domain:
        return None
    if not is_slug_dns_safe(tournament_slug):
        return None
    if not path.startswith('/'):
        path = '/' + path
    # Always lowercase the slug in the hostname (DNS is case-insensitive).
    return f"{scheme}://{tournament_slug.lower()}.{base_domain}{path}"


class SubdomainTournamentMiddleware:
    """Allows accessing tournaments via subdomains, e.g.
    ``https://my-tournament.nekotab.com/motions/`` is internally rewritten so
    Django sees ``/my-tournament/motions/``.

    Key invariants enforced here:

    * **No redirect loops.**  Subdomain hosts are inherently lowercase (DNS is
      case-insensitive).  Exact slug mismatches due to case are resolved by a
      case-insensitive DB lookup rather than a redirect.
    * Requests on a recognised tournament subdomain get
      ``request.subdomain_tournament`` set to the slug *as stored in the DB*
      so downstream code (templates, ``DebateMiddleware``) can detect it.
    * Global routes (``/static/``, ``/admin/``, etc.) are never rewritten.
    """

    RESERVED_SUBDOMAINS_DEFAULT = {
        'www', 'admin', 'api', 'static', 'media', 'jet', 'database',
    }

    BAD_PREFIXES = (
        '/static/', '/media/', '/database/', '/api/',
        '/analytics/', '/accounts/', '/campaigns/', '/notifications/',
        '/summernote/', '/jet/', '/organizations/', '/archive/',
        '/forum/', '/motions-bank/', '/support/', '/tickets/', '/tools/', '/me/', '/login/',
        '/tournament/', '/donate/', '/uploads/', '/favicon.ico',
        '/debate-motions/', '/debate-topics/', '/debate-motion-bank/', '/debate-schedule-planner/',
        '/debate-registration-forms/', '/debate-website-builder/', '/debate-ticketing/',
        # Global, not tournament-scoped: the premium purchase page and the
        # Lemon Squeezy webhook. Without this the "Unlock" link 404s on every
        # subdomain-served tournament, because /premium/<pk>/ would be
        # rewritten to /<slug>/premium/<pk>/ — and since that page is also the
        # paywall's redirect target, omitting it 404s exactly the people who
        # are trying to pay.
        '/donations/', '/premium/', '/pricing/', '/tournaments/', '/bkash/',
        '/i18n/', '/jsi18n/',
        '/register/', '/start/', '/create/', '/style/', '/load-demo/', '/claim/',
        '/unsubscribe/', '/for-organizers/',
        '/free-debate-tab-software/', '/debate-tournament-software/', '/bp-debate-tabulation/', '/tabroom-alternative/',
        '/calicotab-alternative/', '/debate-data-alternative/', '/congress-debate-tabulation/',
        '/weekly/', '/server/', '/hq/', '/online-debate-competition/', '/import-from-calicotab/', '/debate-tournament-analyzer/',
        '/sitemap.xml', '/robots.txt', '/ads.txt', '/llms.txt', '/llms-full.txt',
        # NekoTab portal pages (private app): dashboard, Emet, team, competitions, join.
        '/portal/', '/emet/', '/team/', '/competitions/', '/join/', '/club/',
        '/learn/', '/about/', '/contact/', '/privacy/', '/terms/', '/disclaimer/',
        # NOTE: /admin/ is intentionally NOT listed here. On a tournament subdomain,
        # /admin/... means the tournament admin section and must be rewritten.
        # The bare-domain Django admin (nekotab.com/admin/) is never affected
        # because BAD_PREFIXES is only checked after a tournament subdomain is confirmed.
    )

    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled = getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False)
        self.base_domain = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
        reserved = getattr(settings, 'RESERVED_SUBDOMAINS', None)
        self.reserved = set(reserved) if reserved is not None else self.RESERVED_SUBDOMAINS_DEFAULT
        self.slug_re = _DNS_LABEL_RE

    def _extract_tournament_subdomain(self, request):
        """Extract tournament slug from the Host header subdomain.
        Returns the slug string (always lowercase), or None."""
        try:
            host = request.get_host().split(':')[0].lower()
        except Exception:
            return None

        if not host or not host.endswith(self.base_domain):
            return None

        subpart = host[:-len(self.base_domain)].rstrip('.')
        if not subpart or '.' in subpart:
            return None

        if subpart in self.reserved or not self.slug_re.match(subpart):
            return None

        return subpart

    def __call__(self, request):
        # Always initialise so downstream code can rely on the attribute.
        request.subdomain_tournament = None

        if not self.enabled or not self.base_domain:
            return self.get_response(request)

        label = self._extract_tournament_subdomain(request)
        if not label:
            return self.get_response(request)

        # -----------------------------------------------------------------
        # Verify the slug belongs to a real tournament.
        #
        # Because DNS hostnames are case-insensitive, the *label* extracted
        # from the Host header is always lowercase.  The DB slug may have
        # mixed case.  We therefore use a **case-insensitive** existence
        # check and NEVER redirect to a differently-cased hostname (that
        # would loop because browsers re-lowercase the host).
        # -----------------------------------------------------------------
        cache_key = f"subdom_tour_exists_{label}"
        cached = cache.get(cache_key)
        if cached is None:
            # Try exact first (fast path), then case-insensitive.
            cached = (
                Tournament.objects.filter(slug=label).exists()
                or Tournament.objects.filter(slug__iexact=label).exists()
            )
            # Only cache positive results for a long time.  Negative results
            # use a short TTL so that a newly created tournament becomes
            # reachable quickly even if a bot/crawler hit the subdomain first.
            cache.set(cache_key, cached, 300 if cached else 15)

        if not cached:
            logger.warning(
                "Subdomain tournament not found: subdomain=%s, path=%s, "
                "ip=%s, referer=%s",
                label, request.path,
                request.META.get('REMOTE_ADDR', 'unknown'),
                request.META.get('HTTP_REFERER', 'none'),
            )
            return unknown_subdomain_response(request, label, self.base_domain)

        # Tag the request.  Use the lowercase label (matches the hostname the
        # user actually sees in their browser bar).
        request.subdomain_tournament = label

        # -----------------------------------------------------------------
        # Prefix the path so Django's URL resolver matches the existing
        # <slug:tournament_slug>/... patterns — unless already prefixed or
        # the path is a global route.
        # -----------------------------------------------------------------
        if request.path_info.startswith(self.BAD_PREFIXES):
            return self.get_response(request)

        if not request.path_info.startswith(f'/{label}/'):
            # Guard: if the first segment is *another* tournament's slug,
            # don't blindly prepend ours (prevents cross-tournament
            # confusion on subdomain).
            first_seg = request.path_info.strip('/').split('/')[0] if request.path_info.strip('/') else ''
            if first_seg and first_seg != label:
                seg_key = f"subdom_tour_exists_{first_seg}"
                seg_exists = cache.get(seg_key)
                if seg_exists is None:
                    seg_exists = Tournament.objects.filter(slug=first_seg).exists()
                    cache.set(seg_key, seg_exists, 300)
                if seg_exists:
                    return self.get_response(request)

            new_path = f'/{label}{request.path_info}'
            request.path_info = new_path
            request.path = new_path

        return self.get_response(request)


class SubdomainTenantMiddleware:
    """Resolves subdomain to Tournament or Organization workspace.

    Drop-in replacement for ``SubdomainTournamentMiddleware``.  When
    ``ORGANIZATION_WORKSPACES_ENABLED`` is ``False`` (default), behaviour is
    identical to the old middleware — only tournament subdomains are resolved.

    Sets on every request:
        request.tenant_type          — ``'tournament'`` | ``'organization'`` | ``None``
        request.tenant_organization  — ``Organization`` instance or ``None``
        request.subdomain_tournament — slug ``str`` or ``None`` (backward compat)
    """

    RESERVED_SUBDOMAINS_DEFAULT = {
        'www', 'admin', 'api', 'static', 'media', 'jet', 'database',
    }

    BAD_PREFIXES = (
        '/static/', '/media/', '/database/', '/api/',
        '/analytics/', '/accounts/', '/campaigns/', '/notifications/',
        '/summernote/', '/jet/', '/organizations/', '/archive/',
        '/forum/', '/motions-bank/', '/support/', '/tickets/', '/tools/', '/me/', '/login/',
        '/tournament/', '/donate/', '/uploads/', '/favicon.ico',
        '/debate-motions/', '/debate-topics/', '/debate-motion-bank/', '/debate-schedule-planner/',
        '/debate-registration-forms/', '/debate-website-builder/', '/debate-ticketing/',
        # Global, not tournament-scoped: the premium purchase page and the
        # Lemon Squeezy webhook. Without this the "Unlock" link 404s on every
        # subdomain-served tournament, because /premium/<pk>/ would be
        # rewritten to /<slug>/premium/<pk>/ — and since that page is also the
        # paywall's redirect target, omitting it 404s exactly the people who
        # are trying to pay.
        '/donations/', '/premium/', '/pricing/', '/tournaments/', '/bkash/',
        '/i18n/', '/jsi18n/',
        '/register/', '/start/', '/create/', '/style/', '/load-demo/', '/claim/',
        '/unsubscribe/', '/for-organizers/',
        '/free-debate-tab-software/', '/debate-tournament-software/', '/bp-debate-tabulation/', '/tabroom-alternative/',
        '/calicotab-alternative/', '/debate-data-alternative/', '/congress-debate-tabulation/',
        '/weekly/', '/server/', '/hq/', '/online-debate-competition/', '/import-from-calicotab/', '/debate-tournament-analyzer/',
        '/sitemap.xml', '/robots.txt', '/ads.txt', '/llms.txt', '/llms-full.txt',
        # NekoTab portal pages (private app): dashboard, Emet, team, competitions, join.
        '/portal/', '/emet/', '/team/', '/competitions/', '/join/', '/club/',
        '/learn/', '/about/', '/contact/', '/privacy/', '/terms/', '/disclaimer/',
        # NOTE: /admin/ is intentionally NOT listed here. On a tournament subdomain,
        # /admin/... means the tournament admin section and must be rewritten.
        # The bare-domain Django admin (nekotab.com/admin/) is never affected
        # because BAD_PREFIXES is only checked after a tournament subdomain is confirmed.
    )

    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled = getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False)
        self.base_domain = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
        self.org_workspaces_enabled = getattr(settings, 'ORGANIZATION_WORKSPACES_ENABLED', False)
        reserved = getattr(settings, 'RESERVED_SUBDOMAINS', None)
        self.reserved = set(reserved) if reserved is not None else self.RESERVED_SUBDOMAINS_DEFAULT
        self.slug_re = _DNS_LABEL_RE

    # -- subdomain extraction --------------------------------------------------

    def _extract_raw_subdomain(self, request):
        """Extract the raw subdomain label from the Host header.

        Returns the label (always lowercase) or ``None``.  Does **not**
        filter out reserved subdomains — callers must check that.
        """
        try:
            host = request.get_host().split(':')[0].lower()
        except (KeyError, ValueError, DisallowedHost):
            return None

        if not host or not self.base_domain or not host.endswith(self.base_domain):
            return None

        subpart = host[:-len(self.base_domain)].rstrip('.')
        if not subpart or '.' in subpart:
            return None

        if not self.slug_re.match(subpart):
            return None

        return subpart

    def _extract_subdomain(self, request):
        """Extract a *tenant-eligible* subdomain label.

        Returns ``None`` for reserved subdomains.
        """
        label = self._extract_raw_subdomain(request)
        if label and label in self.reserved:
            return None
        return label

    # -- tenant resolution -----------------------------------------------------

    def _tournament_exists(self, label):
        """Check (with cache) whether *label* belongs to a tournament."""
        cache_key = f"subdom_tour_exists_{label}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        exists = (
            Tournament.objects.filter(slug=label).exists()
            or Tournament.objects.filter(slug__iexact=label).exists()
        )
        cache.set(cache_key, exists, 300 if exists else 15)
        return exists

    def _get_workspace_org(self, label):
        """Return the Organization for *label* if it has workspaces enabled.

        Returns the Organization instance or ``None``.
        """
        cache_key = f"org_obj_{label}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached if cached != '__none__' else None
        from organizations.models import Organization
        try:
            org = Organization.objects.get(slug__iexact=label, is_workspace_enabled=True)
        except Organization.DoesNotExist:
            cache.set(cache_key, '__none__', 15)
            return None
        cache.set(cache_key, org, 300)
        return org

    def _resolve_tenant(self, label):
        """Resolve *label* to a (tenant_type, value) pair.

        Returns one of:
          ('tournament', slug_str)
          ('organization', Organization)
          (None, None)
        """
        if not self.org_workspaces_enabled:
            # Legacy mode: tournament-only
            if self._tournament_exists(label):
                return ('tournament', label)
            return (None, None)

        # Full mode: tournament-first, then organization
        if self._tournament_exists(label):
            return ('tournament', label)
        org = self._get_workspace_org(label)
        if org:
            return ('organization', org)
        return (None, None)

    # -- request handling ------------------------------------------------------

    def __call__(self, request):
        # Always initialise so downstream code can rely on the attributes.
        request.tenant_type = None
        request.tenant_organization = None
        request.subdomain_tournament = None  # backward compat

        if not self.enabled or not self.base_domain:
            return self.get_response(request)

        # Redirect reserved subdomains (www, admin, api, …) to the bare domain.
        raw_label = self._extract_raw_subdomain(request)
        if raw_label and raw_label in self.reserved:
            scheme = 'https' if request.is_secure() else 'http'
            dest = f"{scheme}://{self.base_domain}{request.get_full_path()}"
            return HttpResponsePermanentRedirect(dest)

        label = self._extract_subdomain(request)
        if not label:
            return self.get_response(request)

        # Org/tournament resolution touches the DB; never let a transient DB
        # error (connection drop, etc.) bubble up as an unhandled 500. On any
        # exception, treat the request as having no tenant and continue.
        try:
            tenant_type, value = self._resolve_tenant(label)
        except Exception:
            logger.exception(
                "SubdomainTenantMiddleware: tenant resolution failed for "
                "subdomain=%s, path=%s", label, request.path,
            )
            request.tenant_type = None
            request.tenant_organization = None
            request.subdomain_tournament = None
            return self.get_response(request)

        if tenant_type == 'tournament':
            return self._handle_tournament(request, label)
        elif tenant_type == 'organization':
            return self._handle_organization(request, value)
        else:
            return self._handle_not_found(request, label)

    # -- tournament path (identical to SubdomainTournamentMiddleware) -----------

    def _handle_tournament(self, request, label):
        """Rewrite the path for a tournament subdomain — identical behaviour
        to ``SubdomainTournamentMiddleware``."""
        request.tenant_type = 'tournament'
        request.subdomain_tournament = label

        # Skip rewriting for global routes
        if request.path_info.startswith(self.BAD_PREFIXES):
            return self.get_response(request)

        if not request.path_info.startswith(f'/{label}/'):
            # Guard: if the first segment is another tournament's slug,
            # don't blindly prepend ours.
            first_seg = request.path_info.strip('/').split('/')[0] if request.path_info.strip('/') else ''
            if first_seg and first_seg != label:
                seg_key = f"subdom_tour_exists_{first_seg}"
                seg_exists = cache.get(seg_key)
                if seg_exists is None:
                    seg_exists = Tournament.objects.filter(slug=first_seg).exists()
                    cache.set(seg_key, seg_exists, 300)
                if seg_exists:
                    return self.get_response(request)

            new_path = f'/{label}{request.path_info}'
            request.path_info = new_path
            request.path = new_path

        return self.get_response(request)

    # -- organization workspace path -------------------------------------------

    # Two-tier access model:
    #   Public paths  — accessible to anyone (unauthenticated or authenticated
    #                   non-members). These serve the public-facing org website,
    #                   event pages, forms, and schedules.
    #   Workspace paths — /workspace/ and /api/ require an active org membership.
    #                     Everything else defaults to public.
    _WORKSPACE_PATH_PREFIXES = ('/workspace/', '/api/')

    def _handle_organization(self, request, org):
        """Set request attributes for an organization workspace.

        Does NOT rewrite ``path_info`` — the org workspace has its own URL
        config set via ``request.urlconf``.
        """
        request.tenant_type = 'organization'
        request.tenant_organization = org

        # Only enforce membership on workspace/API paths. Public pages
        # (org website, event listings, forms, schedules, etc.) are open
        # to any visitor — including authenticated users who are not members.
        is_workspace_path = request.path.startswith(self._WORKSPACE_PATH_PREFIXES)

        if is_workspace_path and request.user.is_authenticated:
            # Cache per (user_id, org_id) for 300 s; invalidated by org signals.
            # IMPORTANT: this key is shared with organizations.workspace_mixins
            # ._resolve_membership, which stores a (role, pk) tuple for members
            # and False for non-members. We MUST use the same value format here,
            # otherwise the two writers poison each other's reads (a bool stored
            # here would make the mixin's `role, pk = cached` unpack raise).
            member_key = f"org:member:{request.user.pk}:{org.pk}"
            cached = cache.get(member_key)
            if isinstance(cached, (tuple, list)) and len(cached) == 2:
                is_member = True
            elif cached is False:
                is_member = False
            else:
                from organizations.models import OrganizationMembership
                membership = OrganizationMembership.objects.filter(
                    user=request.user, organization=org,
                ).first()
                cache.set(
                    member_key,
                    (membership.role, membership.pk) if membership else False,
                    300,
                )
                is_member = membership is not None
            if not is_member:
                raise PermissionDenied(
                    "You are not a member of this organization."
                )

        request.urlconf = 'organizations.workspace_urls'
        return self.get_response(request)

    # -- not found -------------------------------------------------------------

    def _handle_not_found(self, request, label):
        """Return a 404 for an unrecognised subdomain."""
        logger.warning(
            "Subdomain tenant not found: subdomain=%s, path=%s, "
            "ip=%s, referer=%s",
            label, request.path,
            request.META.get('REMOTE_ADDR', 'unknown'),
            request.META.get('HTTP_REFERER', 'none'),
        )
        return unknown_subdomain_response(request, label, self.base_domain, 'Not found')
