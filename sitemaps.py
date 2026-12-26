import logging

from django.core.exceptions import FieldError
from django.db import DatabaseError
from django.db.models import Q
from django.conf import settings
from django.contrib.sitemaps import Sitemap
from django.urls import NoReverseMatch, reverse

from tournaments.models import Tournament


logger = logging.getLogger(__name__)


def _has_ticket_events():
    from tickets.views_public import events_on_sale
    return events_on_sale().exists()


def _has_competitions():
    from portal.models import Competition
    return Competition.objects.filter(is_published=True).exists()


def _server_open():
    from arena.services import public_launch
    return public_launch()


# Listing pages that say "nothing here yet" until there is something to list. They are
# noindex while empty, so they leave the sitemap too.
EMPTY_LISTINGS = {'tickets:index': _has_ticket_events, 'portal-competitions': _has_competitions,
                  'arena:home': _server_open}


class StaticViewSitemap(Sitemap):
    _priorities = {
        'tabbycat-index': 1.0,
        'motions': 1.0,
        'seo-motion-bank': 0.95,
        'tickets:index': 0.9,
        'seo-free-tab': 0.9,
        'seo-tournament-software': 0.95,
        'seo-bp-tab': 0.9,
        'seo-tabroom-alt': 0.9,
        'seo-calicotab-alt': 0.9,
        'seo-debatedata-alt': 0.9,
        'seo-debate-motions': 0.9,
        'seo-debate-topics': 0.9,
        'seo-schedule-planner': 0.85,
        'seo-debate-forms': 0.85,
        'seo-website-builder': 0.85,
        'seo-debate-ticketing': 0.85,
        'for-organizers': 0.8,
        'contact': 0.7,
        'pricing': 0.8,
        'donate': 0.5,
        'portal-competitions': 0.8,
        'portal-emet-about': 0.8,
        'arena:home': 0.8,
        'portal-team': 0.6,
        'portal-join': 0.6,
    }

    _changefreqs = {
        'tabbycat-index': 'daily',
        'motions': 'daily',
        'tickets:index': 'daily',
        'seo-free-tab': 'weekly',
        'seo-tournament-software': 'weekly',
        'seo-bp-tab': 'weekly',
        'seo-tabroom-alt': 'weekly',
        'seo-calicotab-alt': 'weekly',
        'seo-debatedata-alt': 'weekly',
        'seo-debate-motions': 'weekly',
        'seo-debate-topics': 'weekly',
        'seo-motion-bank': 'weekly',
        'seo-schedule-planner': 'monthly',
        'seo-debate-forms': 'monthly',
        'seo-website-builder': 'monthly',
        'seo-debate-ticketing': 'monthly',
        'for-organizers': 'monthly',
        'contact': 'monthly',
        'pricing': 'monthly',
        'donate': 'monthly',
        'portal-competitions': 'weekly',
    }

    def items(self):
        # Only include pages with meaningful content — exclude utility/auth pages
        items = [
            'tabbycat-index',
            'motions',
            'tickets:index',
            'seo-motion-bank',
            'seo-free-tab',
            'seo-tournament-software',
            'seo-bp-tab',
            'seo-tabroom-alt',
            'seo-calicotab-alt',
            'seo-debatedata-alt',
            'seo-debate-motions',
            'seo-debate-topics',
            'seo-schedule-planner',
            'seo-debate-forms',
            'seo-website-builder',
            'seo-debate-ticketing',
            'for-organizers',
            'contact',
            'pricing',
            'donate',
            # Private portal pages; skipped automatically when the app isn't installed.
            'portal-competitions',
            'portal-emet-about',
            'arena:home',
            'portal-team',
            'portal-join',
        ]

        valid_items = []
        for name in items:
            try:
                reverse(name)
            except NoReverseMatch:
                logger.warning("Skipping sitemap item with missing route: %s", name)
                continue
            if name in EMPTY_LISTINGS and not EMPTY_LISTINGS[name]():
                continue
            valid_items.append(name)

        return valid_items

    def location(self, item):
        try:
            return reverse(item)
        except NoReverseMatch:
            logger.warning("Sitemap location resolution failed for item: %s", item)
            return '/'

    def priority(self, item):
        return self._priorities.get(item, 0.7)

    def changefreq(self, item):
        return self._changefreqs.get(item, 'weekly')


class TournamentSitemap(Sitemap):
    changefreq = "daily"
    priority = 0.8

    def items(self):
        try:
            # .indexable() is the same rule the tournament's pages use for their
            # "noindex" tag: listing a page here that says "noindex" is an error in
            # Search Console. Tournaments whose director set "Include site in search
            # engines" to anything but "all pages" are left out.
            from options.models import TournamentPreferenceModel
            opted_out = (TournamentPreferenceModel.objects
                         .filter(section='public_features', name='search_engine_indexing')
                         .exclude(raw_value='all').values('instance_id'))
            from tournaments.home_designs import indexable_home_slugs
            return (Tournament.objects
                    .filter(Q(pk__in=Tournament.objects.indexable().values('pk')) | Q(slug__in=indexable_home_slugs()))
                    .exclude(pk__in=opted_out).order_by('-id'))
        except (FieldError, DatabaseError):
            logger.exception("Failed to build tournament sitemap queryset; returning empty list.")
            return []

    def location(self, obj):
        return f"/{obj.slug}/"

    def get_urls(self, page=1, site=None, protocol=None):
        # A tournament lives on its own subdomain and /<slug>/ on the main site only
        # 301s there, so listing the path made every entry a "page with redirect".
        # List the final address. (A sitemap may list other subdomains of a
        # domain-verified Search Console property.)
        urls = super().get_urls(page=page, site=site, protocol=protocol)
        base = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
        if base and getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False):
            for url in urls:
                url['location'] = f"https://{url['item'].slug}.{base}/"
        return urls

    def lastmod(self, obj):
        # Use updated field if present; else None
        return getattr(obj, 'updated_at', None)


class MotionBankSitemap(Sitemap):
    """Sitemap for individual motion pages — SEO goldmine."""
    changefreq = "weekly"
    priority = 0.9

    def items(self):
        try:
            from motionbank.models import MotionEntry
            from motionbank.seo import sitemap_ids
            # One URL per motion text (copies point their canonical at the primary
            # entry), and only pages that aren't "noindex" for having too little on them.
            return MotionEntry.objects.filter(is_approved=True, pk__in=sitemap_ids()).order_by('-created_at')
        except (FieldError, DatabaseError):
            logger.exception("Failed to build motionbank sitemap queryset; returning empty list.")
            return []

    def location(self, obj):
        return f"/motions-bank/motion/{obj.slug}/"

    def lastmod(self, obj):
        return obj.updated_at


class TicketEventSitemap(Sitemap):
    """Sitemap for public ticket event pages."""
    changefreq = "daily"
    priority = 0.8

    def items(self):
        try:
            from tickets.views_public import events_on_sale
            return events_on_sale().select_related('organization').order_by('pk')
        except (FieldError, DatabaseError, Exception):
            logger.exception("Failed to build ticket event sitemap queryset; returning empty list.")
            return []

    def location(self, obj):
        return f"/tickets/{obj.organization.slug}/{obj.slug}/"

    def lastmod(self, obj):
        return getattr(obj, 'updated_at', None)
