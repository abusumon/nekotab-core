import csv
import io
import json
import logging
import os
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.mail import send_mail
from django.core.cache import cache
from django.db import connection, transaction as db_transaction
from django.db.models import Case, Count, DecimalField, F, IntegerField, Max, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, TruncDate, TruncHour, TruncMonth
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.views.generic import TemplateView, ListView, View

from tournaments.models import SHOWCASE_CACHE_KEY, Tournament, Round
from results.models import BallotSubmission
from motionbank.models import MotionEntry
from participant_crm.models import ParticipantProfile
from participants.models import Speaker, Adjudicator
from donations.models import DonationTransaction
from organizations.models import OrgEvent
from utils.page_cache import cache_page_per_user
from .models import PageView, DailyStats, ActiveSession

User = get_user_model()
logger = logging.getLogger(__name__)

MOTIONBANK_PUBLIC_STATS_CACHE_KEY = 'analytics_motionbank_public_stats_v1'
MOTIONBANK_PUBLIC_STATS_CACHE_TTL = 60 * 15  # 15 minutes

_STYLE_CANONICAL = {
    ' bp': 'BP',
    'bp': 'BP',
    'world schools': 'World Schools',
    'wsdc': 'World Schools',
    'asians/australa': 'Asians/Australs',
    'asians/australs': 'Asians/Australs',
    'australs/asians': 'Asians/Australs',
    'australs': 'Asians/Australs',
    'public forum': 'Public Forum',
    'lincoln-douglas': 'Lincoln-Douglas',
    'policy': 'Policy',
    'cndf': 'CNDF',
    'cp': 'CP',
}


def _normalize_motion_style(raw_style):
    style = (raw_style or '').strip()
    if not style:
        return 'Unknown'
    return _STYLE_CANONICAL.get(style.lower(), style)


def _get_public_motionbank_stats():
    """Return motion totals/breakdown from the public /motions dataset (with DB fallback)."""
    cached = cache.get(MOTIONBANK_PUBLIC_STATS_CACHE_KEY)
    if cached is not None:
        return cached

    db_total = MotionEntry.objects.count()
    db_by_format = list(
        MotionEntry.objects.values('format').annotate(count=Count('id')).order_by('-count')[:6]
    )

    stats = {
        'total_motions': db_total,
        'motions_by_format': db_by_format,
        'motion_stats_source': 'db',
        'motions_db_entries': db_total,
    }

    try:
        path = os.path.join(
            os.path.dirname(settings.BASE_DIR),
            'Motion-Bank',
            'motions-version-01.json',
        )
        with open(path, encoding='utf-8') as f:
            data = json.load(f)

        style_counts = {}
        for item in data:
            style = _normalize_motion_style(item.get('style'))
            style_counts[style] = style_counts.get(style, 0) + 1

        motions_by_format = [
            {'format': style, 'count': count}
            for style, count in sorted(style_counts.items(), key=lambda kv: kv[1], reverse=True)[:6]
        ]

        stats = {
            'total_motions': len(data),
            'motions_by_format': motions_by_format,
            'motion_stats_source': 'public-json',
            'motions_db_entries': db_total,
        }
    except Exception:
        logger.warning('Falling back to DB-backed motion stats on analytics dashboard', exc_info=True)

    cache.set(MOTIONBANK_PUBLIC_STATS_CACHE_KEY, stats, MOTIONBANK_PUBLIC_STATS_CACHE_TTL)
    return stats


class SuperuserRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    """Only superusers can access the dashboard."""
    login_url = '/accounts/login/'
    raise_exception = False

    def test_func(self):
        return self.request.user.is_authenticated and self.request.user.is_superuser

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            # Authenticated but not superuser — redirect to home instead of 403
            return redirect('/')
        return super().handle_no_permission()


def _rate(numerator, denominator):
    """'12.3% of previous stage', or an em dash when the stage above is empty."""
    if not denominator:
        return '—'
    return '%.1f%% of previous' % (numerator * 100.0 / denominator)


def _pct_delta(current, previous):
    """Percent change, or None when there is no baseline to compare against.

    Returns None rather than 0 or 100 when `previous` is zero: "up 100%" from a
    base of nothing is noise, and showing it next to a real percentage invites
    the reader to compare two things that are not comparable. The template
    renders None as a dash.
    """
    if not previous:
        return None
    return round((current - previous) * 100.0 / previous, 1)


#: Visits that arrived from an AI assistant: the referrer host it sends, or the
#: utm_source it appends to the links it cites (ChatGPT adds utm_source=chatgpt.com).
AI_REFERRAL_SOURCES = [
    ('ChatGPT', ('chatgpt.com', 'chat.openai.com'), 'utm_source=chatgpt.com'),
    ('Perplexity', ('perplexity.ai',), 'utm_source=perplexity'),
    ('Claude', ('claude.ai',), 'utm_source=claude'),
    ('Gemini', ('gemini.google.com', 'bard.google.com'), 'utm_source=gemini'),
    ('Copilot', ('copilot.microsoft.com', 'copilot.cloud.microsoft'), 'utm_source=copilot'),
    ('DeepSeek', ('chat.deepseek.com',), 'utm_source=deepseek'),
    ('Grok', ('grok.com',), 'utm_source=grok'),
    ('Meta AI', ('meta.ai',), 'utm_source=meta'),
]


def classify_ai_referral(referer, full_url):
    """The assistant a visit came from, or None. First match wins."""
    referer, full_url = (referer or '').lower(), (full_url or '').lower()
    for name, hosts, utm in AI_REFERRAL_SOURCES:
        if utm in full_url or any(host in referer for host in hosts):
            return name
    return None


def _ai_referral_stats(since):
    """Visits per assistant and the pages they landed on, since `since`.

    One pass over the period: the database narrows to rows that mention any
    assistant (few), then Python attributes each to exactly one source.
    """
    from collections import Counter
    q = Q()
    for _name, hosts, utm in AI_REFERRAL_SOURCES:
        q |= Q(full_url__icontains=utm)
        for host in hosts:
            q |= Q(referer__icontains=host)
    sources, landing = Counter(), Counter()
    rows = PageView.objects.filter(timestamp__gte=since).filter(q).values_list('referer', 'full_url', 'path')
    for referer, full_url, path in rows.iterator():
        name = classify_ai_referral(referer, full_url)
        if name:
            sources[name] += 1
            landing[path] += 1
    return {
        'sources': [{'source': n, 'count': c} for n, c in sources.most_common()],
        'total': sum(sources.values()),
        'landing': landing.most_common(8),
    }


@method_decorator(cache_page_per_user(60), name='get')
class DashboardView(SuperuserRequiredMixin, TemplateView):
    """Main analytics dashboard.

    Every headline number carries a same-length prior-period comparison. A bare
    total answers "how many" but not "is that good", which is the question an
    operator actually opens this page with — so the delta is part of the metric,
    not a decoration.
    """
    template_name = 'analytics/dashboard.html'

    def _period_metrics(self, now):
        """Headline counters for the last 24h/7d/30d, each against its own
        immediately-preceding window of the same length."""
        windows = {'24h': timedelta(hours=24), '7d': timedelta(days=7), '30d': timedelta(days=30)}
        out = {}
        for label, span in windows.items():
            cur_from, prev_from = now - span, now - (span * 2)

            views_cur = PageView.objects.filter(timestamp__gte=cur_from).count()
            views_prev = PageView.objects.filter(
                timestamp__gte=prev_from, timestamp__lt=cur_from).count()

            uniq_cur = PageView.objects.filter(
                timestamp__gte=cur_from).values('session_key').distinct().count()
            uniq_prev = PageView.objects.filter(
                timestamp__gte=prev_from, timestamp__lt=cur_from
            ).values('session_key').distinct().count()

            signups_cur = User.objects.filter(date_joined__gte=cur_from).count()
            signups_prev = User.objects.filter(
                date_joined__gte=prev_from, date_joined__lt=cur_from).count()

            ballots_cur = BallotSubmission.objects.filter(timestamp__gte=cur_from).count()
            ballots_prev = BallotSubmission.objects.filter(
                timestamp__gte=prev_from, timestamp__lt=cur_from).count()

            tourn_cur = Tournament.objects.filter(created_at__gte=cur_from).count()
            tourn_prev = Tournament.objects.filter(
                created_at__gte=prev_from, created_at__lt=cur_from).count()

            out[label] = {
                'views': views_cur, 'views_delta': _pct_delta(views_cur, views_prev),
                'uniques': uniq_cur, 'uniques_delta': _pct_delta(uniq_cur, uniq_prev),
                'signups': signups_cur, 'signups_delta': _pct_delta(signups_cur, signups_prev),
                'ballots': ballots_cur, 'ballots_delta': _pct_delta(ballots_cur, ballots_prev),
                'tournaments': tourn_cur, 'tournaments_delta': _pct_delta(tourn_cur, tourn_prev),
            }
        return out

    def _revenue(self, now):
        """Paid-grant counts and money in, split by currency. Never raises.

        Amounts are grouped by currency and never summed across them. Card
        payments are recorded in USD and bKash claims in BDT, so a single total
        would be adding dollars to taka — 510 BDT is about five dollars, not
        five hundred, and a combined figure overstates revenue by roughly
        two orders of magnitude on every bKash payment.

        Wrapped because a reporting query must not be able to take the whole
        dashboard down.
        """
        blank = {'paid_total': 0, 'paid_30d': 0, 'revenue_by_currency': [],
                 'revenue_30d_by_currency': [], 'promo_unused': 0, 'available': False}
        try:
            from donations.models import PromoCode, TournamentAdFree
        except ImportError:
            return blank
        try:
            last_30d = now - timedelta(days=30)
            grants = TournamentAdFree.objects.filter(active=True)

            def by_currency(qs):
                return [
                    {'currency': r['currency'] or '—', 'amount': r['amount'], 'count': r['n']}
                    for r in qs.values('currency').annotate(
                        amount=Coalesce(Sum('amount'), Value(Decimal('0.00')),
                                        output_field=DecimalField()),
                        n=Count('id'),
                    ).order_by('-amount')
                ]

            return {
                'paid_total': grants.count(),
                'paid_30d': grants.filter(purchased_at__gte=last_30d).count(),
                'revenue_by_currency': by_currency(grants),
                'revenue_30d_by_currency': by_currency(
                    grants.filter(purchased_at__gte=last_30d)),
                'promo_unused': PromoCode.objects.filter(used=False).count(),
                'available': True,
            }
        except Exception:
            logger.exception('Dashboard revenue lookup failed')
            return blank

    def _health(self):
        """Operational vitals: database size and how far back analytics reach.

        Cheap enough to run inline — pg_database_size is a catalogue read, not a
        scan. Returns partial data rather than failing the page.
        """
        health = {'db_size': None, 'db_bytes': 0, 'oldest_pageview': None, 'pageview_rows': 0}
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_size_pretty(pg_database_size(current_database())), "
                            "pg_database_size(current_database())")
                row = cur.fetchone()
                health['db_size'], health['db_bytes'] = row[0], row[1]
        except Exception:
            logger.warning('Dashboard could not read database size', exc_info=True)
        try:
            health['pageview_rows'] = PageView.objects.count()
            oldest = PageView.objects.order_by('timestamp').values_list('timestamp', flat=True).first()
            health['oldest_pageview'] = oldest
        except Exception:
            logger.warning('Dashboard could not read pageview range', exc_info=True)
        return health

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # --- Comparisons, money, and vitals (the additions) ---
        periods = self._period_metrics(now)
        context['periods'] = periods
        context['period_json'] = json.dumps({
            k: {kk: (float(vv) if vv is not None else None) for kk, vv in v.items()}
            for k, v in periods.items()
        })
        context.update(self._revenue(now))
        context.update(self._health())

        # Conversion funnel over 30 days. Absolute counts, not just rates: a
        # rate alone hides whether the stage moved at all.
        last30 = now - timedelta(days=30)
        f_visitors = PageView.objects.filter(
            timestamp__gte=last30).values('session_key').distinct().count()
        f_signups = User.objects.filter(date_joined__gte=last30).count()
        f_tournaments = Tournament.objects.filter(created_at__gte=last30).count()
        f_paid = 0
        try:
            from donations.models import TournamentAdFree
            f_paid = TournamentAdFree.objects.filter(
                active=True, purchased_at__gte=last30).count()
        except Exception:
            pass
        context['funnel'] = [
            {'label': 'Visitors', 'value': f_visitors, 'note': 'unique sessions'},
            {'label': 'Signed up', 'value': f_signups,
             'note': _rate(f_signups, f_visitors)},
            {'label': 'Created a tournament', 'value': f_tournaments,
             'note': _rate(f_tournaments, f_signups)},
            {'label': 'Paid', 'value': f_paid, 'note': _rate(f_paid, f_tournaments)},
        ]
        context['funnel_max'] = max(f_visitors, 1)

        # Tournaments with activity in the last 24h — "live right now" in the
        # only sense that matters operationally.
        context['tournaments_active_now'] = Tournament.objects.filter(
            round__debate__ballotsubmission__timestamp__gte=now - timedelta(hours=24),
        ).distinct().count()
        
        # Time ranges
        last_24h = now - timedelta(hours=24)
        last_7d = now - timedelta(days=7)
        last_30d = now - timedelta(days=30)
        
        # Real-time live visitors (exclude health-check paths)
        ActiveSession.cleanup_stale()
        live_sessions = ActiveSession.objects.exclude(current_path='/health/')
        context['live_visitors'] = live_sessions.count()
        context['active_sessions'] = live_sessions[:10]
        
        # === TRAFFIC STATS ===
        traffic_stats = PageView.objects.aggregate(
            today_views=Count('id', filter=Q(timestamp__gte=today_start)),
            today_unique=Count('session_key', filter=Q(timestamp__gte=today_start), distinct=True),
            views_24h=Count('id', filter=Q(timestamp__gte=last_24h)),
            views_7d=Count('id', filter=Q(timestamp__gte=last_7d)),
            views_30d=Count('id', filter=Q(timestamp__gte=last_30d)),
            unique_24h=Count('session_key', filter=Q(timestamp__gte=last_24h), distinct=True),
            unique_7d=Count('session_key', filter=Q(timestamp__gte=last_7d), distinct=True),
        )
        context.update(traffic_stats)
        
        # === USER STATS ===
        user_stats = User.objects.aggregate(
            total_users=Count('id'),
            users_with_email=Count('id', filter=Q(email__isnull=False) & ~Q(email='')),
            superusers=Count('id', filter=Q(is_superuser=True)),
            staff_users=Count('id', filter=Q(is_staff=True)),
            today_signups=Count('id', filter=Q(date_joined__gte=today_start)),
        )
        context.update(user_stats)
        
        # Recent signups
        context['recent_signups'] = User.objects.order_by('-date_joined')[:10]
        
        # Signups over time (last 30 days)
        signups_by_day = User.objects.filter(
            date_joined__gte=last_30d
        ).annotate(
            day=TruncDate('date_joined')
        ).values('day').annotate(
            count=Count('id')
        ).order_by('day')
        context['signups_chart_data'] = json.dumps([
            {'date': str(s['day']), 'count': s['count']} for s in signups_by_day
        ])
        
        # === TOURNAMENT STATS ===
        tournament_stats = Tournament.objects.aggregate(
            total_tournaments=Count('id'),
            active_tournaments=Count('id', filter=Q(active=True)),
        )
        context.update(tournament_stats)

        # === PARTICIPANT STATS (real counts — not email-gated CRM) ===
        context['total_speakers'] = Speaker.objects.count()
        context['total_adjudicators'] = Adjudicator.objects.count()

        # Recent tournaments with real participant counts
        context['recent_tournaments'] = Tournament.objects.select_related('owner').annotate(
            num_teams=Count('team', distinct=True),
            num_speakers=Count('team__speaker', distinct=True),
            num_adjudicators=Count('adjudicator', distinct=True),
        ).order_by('-id')[:10]

        # === DEBATE STATS ===
        total_rounds = Round.objects.count()
        context['total_rounds'] = total_rounds
        
        # Ballots
        ballot_stats = BallotSubmission.objects.aggregate(
            total_ballots=Count('id'),
            ballots_today=Count('id', filter=Q(timestamp__gte=today_start)),
            ballots_7d=Count('id', filter=Q(timestamp__gte=last_7d)),
        )
        context.update(ballot_stats)
        
        # === TRAFFIC BY HOUR (last 24h) ===
        hourly_traffic = PageView.objects.filter(
            timestamp__gte=last_24h
        ).annotate(
            hour=TruncHour('timestamp')
        ).values('hour').annotate(
            count=Count('id')
        ).order_by('hour')
        context['hourly_chart_data'] = json.dumps([
            {'hour': h['hour'].strftime('%H:%M'), 'count': h['count']} for h in hourly_traffic
        ])
        
        # === TOP PAGES ===
        top_pages = PageView.objects.filter(
            timestamp__gte=last_7d
        ).values('path').annotate(
            count=Count('id')
        ).order_by('-count')[:10]
        context['top_pages'] = top_pages
        
        # === DEVICE BREAKDOWN ===
        devices = PageView.objects.filter(
            timestamp__gte=last_7d
        ).values('device_type').annotate(
            count=Count('id')
        ).order_by('-count')
        device_stats = {d['device_type']: d['count'] for d in devices}
        context['device_stats'] = device_stats
        context['device_total'] = sum(device_stats.values()) or 1  # avoid division by zero
        
        # === BROWSER BREAKDOWN ===
        browsers = PageView.objects.filter(
            timestamp__gte=last_7d
        ).values('browser').annotate(
            count=Count('id')
        ).order_by('-count')[:5]
        context['browser_stats'] = browsers
        
        # === COUNTRY BREAKDOWN ===
        countries = PageView.objects.filter(
            timestamp__gte=last_7d
        ).exclude(country='').values('country').annotate(
            count=Count('id')
        ).order_by('-count')[:10]
        context['country_stats'] = countries
        
        # === REFERRERS ===
        referrers = PageView.objects.filter(
            timestamp__gte=last_7d
        ).exclude(referer='').values('referer').annotate(
            count=Count('id')
        ).order_by('-count')[:10]
        context['referrer_stats'] = referrers
        context['ai_referral_stats'] = _ai_referral_stats(now - timedelta(days=30))

        # === USER SIGNUP COUNTRIES (inferred from first pageview per user) ===
        from django.db.models import Min
        user_countries = (
            PageView.objects
            .exclude(country='')
            .filter(user__isnull=False)
            .values('user')
            .annotate(first_ts=Min('timestamp'))
            .values('user', 'first_ts', 'country')
        )
        # Aggregate per country
        user_country_map = {}
        for row in PageView.objects.filter(
            user__isnull=False
        ).exclude(country='').values('user', 'country').distinct():
            user_country_map[row['user']] = row['country']
        from collections import Counter
        country_counter = Counter(user_country_map.values())
        context['user_country_stats'] = [
            {'country': c, 'count': n}
            for c, n in country_counter.most_common(10)
        ]

        # === TOURNAMENT-ORIGIN COUNTRIES (visitors of /t/ paths, last 30d) ===
        tournament_countries = (
            PageView.objects
            .filter(timestamp__gte=last_30d, path__startswith='/t/')
            .exclude(country='')
            .values('country')
            .annotate(count=Count('id'))
            .order_by('-count')[:10]
        )
        context['tournament_country_stats'] = list(tournament_countries)

        # === MOTION BANK STATS ===
        motion_stats = _get_public_motionbank_stats()
        context['total_motions'] = motion_stats['total_motions']
        context['motions_by_format'] = motion_stats['motions_by_format']
        context['motion_stats_source'] = motion_stats['motion_stats_source']
        context['motions_db_entries'] = motion_stats['motions_db_entries']

        # === PARTICIPANT CRM STATS ===
        crm = ParticipantProfile.objects
        crm_stats = crm.aggregate(
            crm_total=Count('id'),
            crm_debaters=Count('id', filter=Q(primary_role='debater')),
            crm_adjudicators=Count('id', filter=Q(primary_role='adjudicator')),
            crm_tab_directors=Count('id', filter=Q(primary_role='tab_director')),
            crm_hybrid=Count('id', filter=Q(primary_role='hybrid')),
            crm_subscribed=Count('id', filter=Q(email_subscribed=True)),
            crm_with_email=Count('id', filter=Q(email__isnull=False) & ~Q(email='')),
            crm_new_30d=Count('id', filter=Q(first_seen__gte=last_30d)),
        )
        context.update(crm_stats)
        context['crm_recent'] = crm.order_by('-first_seen')[:8]

        return context


class OwnerDashboardView(SuperuserRequiredMixin, TemplateView):
    """Personal owner command-centre — business health at a glance."""
    template_name = 'analytics/owner_dashboard.html'

    def get_context_data(self, **kwargs):
        from organizations.models import Organization, OrganizationMembership
        from collections import Counter
        context = super().get_context_data(**kwargs)
        context['active_nav'] = 'owner'
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        last_7d  = now - timedelta(days=7)
        last_30d = now - timedelta(days=30)
        last_90d = now - timedelta(days=90)
        this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_start = (this_month_start - timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # === PLATFORM GROWTH ===
        context['total_users'] = User.objects.count()
        context['users_7d']    = User.objects.filter(date_joined__gte=last_7d).count()
        context['users_30d']   = User.objects.filter(date_joined__gte=last_30d).count()
        context['users_this_month'] = User.objects.filter(date_joined__gte=this_month_start).count()
        context['users_last_month'] = User.objects.filter(
            date_joined__gte=last_month_start, date_joined__lt=this_month_start
        ).count()

        # Growth sparkline — daily signups for last 30 days
        signups_daily = (
            User.objects.filter(date_joined__gte=last_30d)
            .annotate(day=TruncDate('date_joined'))
            .values('day').annotate(count=Count('id')).order_by('day')
        )
        context['signups_sparkline'] = json.dumps([
            {'date': str(r['day']), 'count': r['count']} for r in signups_daily
        ])

        # === WORKSPACE HEALTH ===
        context['total_orgs'] = Organization.objects.count()
        context['active_workspaces'] = Organization.objects.filter(is_workspace_enabled=True, is_active=True).count()
        context['orgs_with_tournaments'] = Organization.objects.filter(
            tournaments__isnull=False
        ).distinct().count()

        # Top 10 most active workspaces (by tournament count)
        top_orgs = Organization.objects.filter(
            is_workspace_enabled=True
        ).annotate(
            t_count=Count('tournaments', distinct=True),
            m_count=Count('memberships', distinct=True),
        ).order_by('-t_count')[:10]
        context['top_orgs'] = top_orgs

        # === TOURNAMENT PLATFORM ===
        context['total_tournaments'] = Tournament.objects.count()
        context['active_tournaments'] = Tournament.objects.filter(active=True).count()
        context['total_rounds'] = Round.objects.count()
        context['total_ballots'] = BallotSubmission.objects.count()
        context['ballots_30d']   = BallotSubmission.objects.filter(timestamp__gte=last_30d).count()

        recent_tournaments = Tournament.objects.select_related('owner').annotate(
            t_members=Count('team', distinct=True),
            t_speakers=Count('team__speaker', distinct=True),
            t_adjudicators=Count('adjudicator', distinct=True),
        ).order_by('-id')[:8]
        context['recent_tournaments'] = recent_tournaments

        # === REVENUE / DONATIONS ===
        revenue = DonationTransaction.objects.exclude(
            status__in=[DonationTransaction.Status.FAILED, DonationTransaction.Status.CANCELLED]
        )
        rev_total = revenue.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        rev_30d   = revenue.filter(donated_at__gte=last_30d).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        rev_this_month = revenue.filter(donated_at__gte=this_month_start).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        rev_last_month = revenue.filter(
            donated_at__gte=last_month_start, donated_at__lt=this_month_start
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        context['rev_total']      = rev_total
        context['rev_30d']        = rev_30d
        context['rev_this_month'] = rev_this_month
        context['rev_last_month'] = rev_last_month
        context['rev_growth_pct'] = (
            round(float((rev_this_month - rev_last_month) / rev_last_month * 100), 1)
            if rev_last_month else None
        )
        # Monthly revenue trend (last 6 months)
        rev_monthly = (
            revenue.filter(donated_at__gte=now - timedelta(days=180))
            .annotate(month=TruncMonth('donated_at'))
            .values('month').annotate(total=Sum('amount')).order_by('month')
        )
        context['rev_monthly_chart'] = json.dumps([
            {'month': r['month'].strftime('%b %Y'), 'total': float(r['total'] or 0)}
            for r in rev_monthly
        ])
        context['donor_count'] = revenue.values('donor_email').distinct().count()
        context['donors_30d']  = revenue.filter(donated_at__gte=last_30d).values('donor_email').distinct().count()

        # === TRAFFIC KPIs ===
        ActiveSession.cleanup_stale()
        context['live_visitors'] = ActiveSession.objects.exclude(current_path='/health/').count()
        traffic = PageView.objects.aggregate(
            views_today=Count('id', filter=Q(timestamp__gte=today_start)),
            views_7d=Count('id', filter=Q(timestamp__gte=last_7d)),
            views_30d=Count('id', filter=Q(timestamp__gte=last_30d)),
            unique_7d=Count('session_key', filter=Q(timestamp__gte=last_7d), distinct=True),
        )
        context.update(traffic)

        # Top visitor countries (30d)
        visitor_countries = (
            PageView.objects.filter(timestamp__gte=last_30d)
            .exclude(country='')
            .values('country').annotate(count=Count('id')).order_by('-count')[:8]
        )
        context['visitor_countries'] = list(visitor_countries)

        # === ENGAGEMENT ===
        context['total_speakers']    = Speaker.objects.count()
        context['total_adjudicators'] = Adjudicator.objects.count()

        # Recent sign-ups (last 10)
        context['recent_users'] = User.objects.select_related().order_by('-date_joined')[:10]

        # === SYSTEM HEALTH ===
        try:
            cache.set('_health_check', 1, 5)
            context['redis_ok'] = cache.get('_health_check') == 1
        except Exception:
            context['redis_ok'] = False

        with connection.cursor() as cursor:
            try:
                cursor.execute("SELECT pg_database_size(current_database())")
                db_bytes = cursor.fetchone()[0]
                context['db_size_mb'] = round(db_bytes / 1024 / 1024, 1)
            except Exception:
                context['db_size_mb'] = None

        return context


@method_decorator(cache_page_per_user(60), name='get')
class DonationsAnalyticsView(SuperuserRequiredMixin, TemplateView):
    """Donations-focused analytics dashboard sourced from Lemon webhook data."""
    template_name = 'analytics/donations.html'

    @staticmethod
    def _refund_sum_expression():
        return Sum(
            Case(
                When(refunded_amount__gt=0, then=F('refunded_amount')),
                When(status=DonationTransaction.Status.REFUNDED, then=F('amount')),
                default=Value(Decimal('0.00')),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()

        period = self.request.GET.get('period', '365').strip().lower()
        transactions = DonationTransaction.objects.exclude(
            status__in=[DonationTransaction.Status.FAILED, DonationTransaction.Status.CANCELLED]
        )

        if period != 'all' and period.isdigit():
            since = now - timedelta(days=int(period))
            transactions = transactions.filter(
                Q(donated_at__gte=since)
                | Q(donated_at__isnull=True, first_seen_at__gte=since)
            )

        paid_like = transactions.filter(
            status__in=[DonationTransaction.Status.PAID, DonationTransaction.Status.REFUNDED]
        )

        totals = paid_like.aggregate(
            gross_amount=Sum('amount'),
            refunded_amount=self._refund_sum_expression(),
            transaction_count=Count('id'),
        )

        gross_amount = totals['gross_amount'] or Decimal('0.00')
        refunded_amount = totals['refunded_amount'] or Decimal('0.00')
        net_amount = gross_amount - refunded_amount
        if net_amount < Decimal('0.00'):
            net_amount = Decimal('0.00')

        refunded_tx_count = paid_like.filter(
            Q(status=DonationTransaction.Status.REFUNDED)
            | Q(refunded_amount__gt=0)
        ).count()

        transaction_count = totals['transaction_count'] or 0
        refund_rate = round((refunded_tx_count / transaction_count) * 100, 2) if transaction_count else 0

        unique_email_donors = paid_like.exclude(donor_email='').values('donor_email').distinct().count()
        unique_name_only_donors = paid_like.filter(donor_email='').exclude(donor_name='').values('donor_name').distinct().count()
        unique_donors = unique_email_donors + unique_name_only_donors

        active_supporters = transactions.filter(
            donation_type=DonationTransaction.DonationType.SUBSCRIPTION,
            status=DonationTransaction.Status.PAID,
        ).filter(
            Q(donated_at__gte=now - timedelta(days=30))
            | Q(donated_at__isnull=True, first_seen_at__gte=now - timedelta(days=30))
        ).exclude(donor_email='').values('donor_email').distinct().count()

        monthly_rows = paid_like.annotate(
            month=TruncMonth(Coalesce('donated_at', 'first_seen_at'))
        ).values('month').annotate(
            gross_amount=Sum('amount'),
            refunded_amount=self._refund_sum_expression(),
            donation_count=Count('id'),
        ).order_by('month')

        monthly_chart = {
            'labels': [],
            'gross': [],
            'net': [],
            'refunded': [],
        }
        monthly_table = []

        for row in monthly_rows:
            month = row['month']
            if month is None:
                continue

            month_label = month.strftime('%b %Y')
            gross = row['gross_amount'] or Decimal('0.00')
            refunded = row['refunded_amount'] or Decimal('0.00')
            net = gross - refunded
            if net < Decimal('0.00'):
                net = Decimal('0.00')

            monthly_chart['labels'].append(month_label)
            monthly_chart['gross'].append(float(gross))
            monthly_chart['net'].append(float(net))
            monthly_chart['refunded'].append(float(refunded))

            monthly_table.append({
                'label': month_label,
                'gross': gross,
                'net': net,
                'refunded': refunded,
                'count': row['donation_count'],
            })

        top_donors = paid_like.exclude(donor_email='').values('donor_email').annotate(
            donor_name=Max('donor_name'),
            total_donated=Sum('amount'),
            donation_count=Count('id'),
            last_donated=Max('donated_at'),
        ).order_by('-total_donated')[:10]

        recent_donations = transactions.order_by('-donated_at', '-updated_at')[:25]

        status_breakdown = list(
            transactions.values('status').annotate(count=Count('id')).order_by('-count')
        )

        context.update({
            'active_nav': 'donations',
            'period': period,
            'gross_amount': gross_amount,
            'refunded_amount': refunded_amount,
            'net_amount': net_amount,
            'refund_rate': refund_rate,
            'transaction_count': transaction_count,
            'unique_donors': unique_donors,
            'active_supporters': active_supporters,
            'monthly_chart_data': json.dumps(monthly_chart),
            'monthly_table': monthly_table,
            'top_donors': top_donors,
            'recent_donations': recent_donations,
            'status_breakdown': status_breakdown,
        })
        return context


class UsersListView(SuperuserRequiredMixin, ListView):
    """List all users with detailed information."""
    template_name = 'analytics/users_list.html'
    context_object_name = 'users'
    paginate_by = 50
    
    def get_queryset(self):
        queryset = User.objects.all().order_by('-date_joined')
        
        # Search
        search = self.request.GET.get('search', '')
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search) |
                Q(email__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search)
            )
        
        # Filter by status
        status = self.request.GET.get('status', '')
        if status == 'superuser':
            queryset = queryset.filter(is_superuser=True)
        elif status == 'staff':
            queryset = queryset.filter(is_staff=True)
        elif status == 'active':
            queryset = queryset.filter(is_active=True)
        elif status == 'inactive':
            queryset = queryset.filter(is_active=False)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['status'] = self.request.GET.get('status', '')
        context['total_users'] = User.objects.count()
        context['users_with_email'] = User.objects.exclude(email='').exclude(email__isnull=True).count()
        return context


class TournamentsListView(SuperuserRequiredMixin, ListView):
    """List all tournaments with creator and stats."""
    template_name = 'analytics/tournaments_list.html'
    context_object_name = 'tournaments'
    paginate_by = 50
    
    def get_queryset(self):
        from draw.models import Debate
        from participants.models import Speaker, Adjudicator

        rounds_subq = (
            Round.objects
            .filter(tournament_id=OuterRef('pk'))
            .values('tournament_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        completed_rounds_subq = (
            Round.objects
            .filter(tournament_id=OuterRef('pk'), completed=True)
            .values('tournament_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        debates_subq = (
            Debate.objects
            .filter(round__tournament_id=OuterRef('pk'))
            .values('round__tournament_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        speakers_subq = (
            Speaker.objects
            .filter(team__tournament_id=OuterRef('pk'))
            .values('team__tournament_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        adjudicators_subq = (
            Adjudicator.objects
            .filter(tournament_id=OuterRef('pk'))
            .values('tournament_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )

        queryset = Tournament.objects.select_related('owner').annotate(
            num_rounds=Coalesce(Subquery(rounds_subq, output_field=IntegerField()), Value(0)),
            num_completed_rounds=Coalesce(Subquery(completed_rounds_subq, output_field=IntegerField()), Value(0)),
            num_debates=Coalesce(Subquery(debates_subq, output_field=IntegerField()), Value(0)),
            num_speakers=Coalesce(Subquery(speakers_subq, output_field=IntegerField()), Value(0)),
            num_adjudicators=Coalesce(Subquery(adjudicators_subq, output_field=IntegerField()), Value(0)),
        ).order_by('-id')
        
        # Search
        search = self.request.GET.get('search', '')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(short_name__icontains=search) |
                Q(owner__username__icontains=search)
            )
        
        # Filter by status
        status = self.request.GET.get('status', '')
        if status == 'active':
            queryset = queryset.filter(active=True)
        elif status == 'inactive':
            queryset = queryset.filter(active=False)
        elif status == 'live':
            # "Live" = active tournament with at least one round that has
            # draw_status == 'R' (released) and is not completed
            queryset = queryset.filter(
                active=True,
                round__draw_status=Round.Status.RELEASED,
                round__completed=False,
            ).distinct()
        elif status == 'home_hidden':
            queryset = queryset.filter(hidden_from_home=True)
        elif status == 'broken':
            # Filter to tournaments whose slugs are not DNS-safe
            # (these will have broken subdomain links)
            queryset = queryset.filter(
                Q(slug__contains='_') |
                Q(slug__startswith='-') |
                Q(slug__endswith='-') |
                Q(slug='')
            )
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['status'] = self.request.GET.get('status', '')
        context['total_tournaments'] = Tournament.objects.count()
        context['active_tournaments'] = Tournament.objects.filter(active=True).count()
        # Live tournaments: active with at least one unreleased/in-progress round
        context['live_tournaments'] = Tournament.objects.filter(
            active=True,
            round__draw_status=Round.Status.RELEASED,
            round__completed=False,
        ).distinct().count()
        # Count tournaments with potentially broken slugs (not DNS-safe)
        context['broken_slug_count'] = Tournament.objects.filter(
            Q(slug__contains='_') |
            Q(slug__startswith='-') |
            Q(slug__endswith='-') |
            Q(slug='')
        ).count()
        return context


class EventsModerationView(SuperuserRequiredMixin, TemplateView):
    template_name = 'analytics/events_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_nav'] = 'events'
        query = (self.request.GET.get('q') or '').strip()
        status = (self.request.GET.get('status') or 'pending').strip()
        category = (self.request.GET.get('category') or '').strip()
        origin = (self.request.GET.get('origin') or '').strip()

        events = OrgEvent.objects.select_related('organization', 'created_by').order_by('-created_at')
        if query:
            events = events.filter(Q(title__icontains=query) | Q(institute__icontains=query))
        if status:
            events = events.filter(review_status=status)
        if category:
            events = events.filter(category=category)
        if origin == 'org':
            events = events.filter(organization__isnull=False)
        elif origin == 'individual':
            events = events.filter(organization__isnull=True)

        context['events'] = events[:200]
        context['query'] = query
        context['status'] = status
        context['category'] = category
        context['origin'] = origin
        context['pending_event_count'] = OrgEvent.objects.filter(review_status='pending').count()
        context['category_choices'] = OrgEvent.Category.choices
        return context

    def post(self, request, *args, **kwargs):
        event_id = request.POST.get('event_id')
        action = request.POST.get('action')
        reason = (request.POST.get('rejection_reason') or '').strip()
        event = OrgEvent.objects.select_related('organization', 'created_by').filter(pk=event_id).first()
        if not event:
            messages.error(request, 'Event not found.')
            return redirect('/analytics/events/')

        recipient = ''
        if event.created_by and event.created_by.email:
            recipient = event.created_by.email
        elif event.organization and event.organization.contact_email:
            recipient = event.organization.contact_email

        if action == 'approve':
            event.review_status = 'approved'
            event.rejection_reason = ''
            event.reviewed_by = request.user
            event.reviewed_at = timezone.now()
            event.save(update_fields=['review_status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])
            if recipient:
                try:
                    send_mail(
                        subject=f'Your NekoTab event "{event.title}" was approved',
                        message=f'Your event "{event.title}" is now approved and visible on the public discover page.',
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[recipient],
                        fail_silently=False,
                    )
                except Exception:
                    pass
        elif action == 'reject':
            event.review_status = 'rejected'
            event.rejection_reason = reason
            event.reviewed_by = request.user
            event.reviewed_at = timezone.now()
            event.save(update_fields=['review_status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])
            if recipient:
                try:
                    send_mail(
                        subject=f'Your NekoTab event "{event.title}" was rejected',
                        message=f'Your event "{event.title}" was rejected. Reason: {reason or "No reason provided."}',
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[recipient],
                        fail_silently=False,
                    )
                except Exception:
                    pass

        return redirect('/analytics/events/')


class PromoCodesView(SuperuserRequiredMixin, TemplateView):
    """Mint and review one-time promo codes.

    A promo code unlocks one tournament outright — it is the 100%-off route,
    with no payment processor involved at all. Two ways in: approving a bKash
    payment mints one automatically, or you generate them here to give away.

    Both kinds live in the same table and are told apart by whether they carry
    a bKash request, so "gifted" never gets counted as revenue.

    Not cached: it lists codes you have just created, and a stale page would
    hide them.
    """
    template_name = 'analytics/promo_codes.html'
    MAX_PER_BATCH = 100

    def get_context_data(self, **kwargs):
        from donations.models import PromoCode

        context = super().get_context_data(**kwargs)
        qs = PromoCode.objects.select_related(
            'request', 'used_for_tournament', 'used_by').order_by('-created_at')

        show = (self.request.GET.get('show') or 'all').strip()
        if show == 'unused':
            qs = qs.filter(used=False)
        elif show == 'used':
            qs = qs.filter(used=True)
        elif show == 'gifted':
            qs = qs.filter(request__isnull=True)

        context['codes'] = qs[:200]
        context['show'] = show
        context['total'] = PromoCode.objects.count()
        context['unused'] = PromoCode.objects.filter(used=False).count()
        context['used_count'] = PromoCode.objects.filter(used=True).count()
        context['gifted'] = PromoCode.objects.filter(request__isnull=True).count()
        context['max_batch'] = self.MAX_PER_BATCH
        # Codes generated by the POST that redirected here, shown once so they
        # can be copied. Held in the session rather than the querystring: a
        # promo code in a URL ends up in logs and browser history.
        context['just_created'] = self.request.session.pop('promo_just_created', [])
        return context

    def post(self, request, *args, **kwargs):
        from donations.models import PromoCode

        try:
            count = int(request.POST.get('count') or 1)
        except (TypeError, ValueError):
            count = 0
        if count < 1 or count > self.MAX_PER_BATCH:
            messages.error(request, 'Choose a quantity between 1 and %d.' % self.MAX_PER_BATCH)
            return redirect('analytics:promo_codes')

        note_email = (request.POST.get('issued_to_email') or '').strip()

        created = []
        for _i in range(count):
            code = PromoCode.generate_code()
            if code is None:
                logger.error('Ran out of unique promo codes after %d of %d', len(created), count)
                messages.error(
                    request,
                    'Generated %d of %d before running out of unique codes. Try again.'
                    % (len(created), count))
                break
            # request stays NULL: that is exactly what marks a code as gifted
            # rather than paid, and it is what the reporting split reads.
            created.append(PromoCode(code=code, issued_to_email=note_email))

        if created:
            PromoCode.objects.bulk_create(created)
            request.session['promo_just_created'] = [c.code for c in created]
            messages.success(
                request,
                'Created %d promo code%s. Copy them now — they are shown once.'
                % (len(created), '' if len(created) == 1 else 's'))
        return redirect('analytics:promo_codes')


class DeletePromoCodesView(SuperuserRequiredMixin, View):
    """Revoke unused promo codes.

    POST only, so a crawler following a link cannot destroy codes.

    Refuses to touch used codes: deleting one would erase the audit trail
    linking a redemption to the tournament it unlocked, and it would not
    re-lock that tournament anyway.
    """
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        from donations.models import PromoCode

        codes = request.POST.getlist('codes')
        if not codes:
            messages.error(request, 'No codes selected.')
            return redirect('analytics:promo_codes')

        deleted, _ = PromoCode.objects.filter(code__in=codes, used=False).delete()
        skipped = len(codes) - deleted
        if deleted:
            messages.success(request, 'Revoked %d unused code%s.'
                             % (deleted, '' if deleted == 1 else 's'))
        if skipped > 0:
            messages.error(request, '%d code%s already used and left untouched.'
                           % (skipped, ' was' if skipped == 1 else 's were'))
        return redirect('analytics:promo_codes')


class MonetizationSettingsView(SuperuserRequiredMixin, TemplateView):
    """The monetisation switchboard: ads, the access paywall, the email charge.

    Deliberately not cached — it shows live switch state, and a 60-second cache
    would have you looking at the previous setting right after changing it.

    Each switch is tri-state: on, off, or "use the environment default". The
    third is what every flag starts as, so this page changes nothing until you
    actually pick something. Saving writes the singleton and busts the flag
    cache, so a change is live on the next request rather than after the TTL.
    """
    template_name = 'analytics/monetization.html'

    #: One-click presets. Each maps a name to the full flag set it applies, so
    #: returning to a known configuration is a single button rather than three
    #: correct guesses.
    PRESETS = {
        'premium_paywall': {
            'label': 'Paywall tournaments, no ads',
            'ads_enabled': False,
            'premium_gate_enabled': True,
        },
        'free_with_ads': {
            'label': 'Free tournaments, show ads',
            'ads_enabled': True,
            'premium_gate_enabled': False,
        },
        'all_free': {
            'label': 'Everything free, no ads',
            'ads_enabled': False,
            'premium_gate_enabled': False,
        },
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        try:
            from donations.flags import FLAG_DEFAULTS, all_flags
            from donations.models import MonetizationSettings
            row = MonetizationSettings.get()
            context['flags'] = all_flags()
            context['flag_names'] = list(FLAG_DEFAULTS)
            context['row'] = row
            context['presets'] = self.PRESETS
            context['available'] = True
        except Exception:
            logger.exception('Monetization settings page could not load the flags')
            context['available'] = False
        return context

    def post(self, request, *args, **kwargs):
        from donations.models import MonetizationSettings

        row = MonetizationSettings.get()
        preset = request.POST.get('preset') or ''

        if preset:
            spec = self.PRESETS.get(preset)
            if not spec:
                messages.error(request, 'Unknown preset.')
                return redirect('analytics:monetization')
            for name in ('ads_enabled', 'premium_gate_enabled'):
                setattr(row, name, spec[name])
            row.updated_by = request.user
            row.save()
            messages.success(request, 'Applied preset: %s.' % spec['label'])
            return redirect('analytics:monetization')

        # Manual form: each switch posts 'on', 'off', or 'default'.
        for name in ('ads_enabled', 'premium_gate_enabled'):
            choice = request.POST.get(name, 'default')
            if choice == 'on':
                setattr(row, name, True)
            elif choice == 'off':
                setattr(row, name, False)
            else:
                setattr(row, name, None)  # defer to the environment
        row.updated_by = request.user
        row.save()
        messages.success(request, 'Monetization settings saved.')
        return redirect('analytics:monetization')


class PaidUsersView(SuperuserRequiredMixin, TemplateView):
    """Everyone who has actually paid, one row per customer.

    Grouped by the paying *account*, not by payment: the same person buying
    two tournaments is one customer with two grants, which is the unit that
    matters for "the first N paying customers" campaigns.

    Only counts grants with ``amount > 0``. Redeeming a promo code writes a
    grant exactly like a real payment does, so without that filter every
    gifted unlock would show up here as revenue.

    Names come off the payment, not the account: checkout always captures a
    name while these accounts frequently have none, and the account that paid
    twice carries two different purchaser names and an empty account name.

    Money is never summed across currencies — see the revenue card for why.
    """
    template_name = 'analytics/paid_users.html'

    def get_context_data(self, **kwargs):
        from donations.models import (BkashPaymentRequest, DonationTransaction,
                                      PremiumGiftSent, TournamentAdFree)

        context = super().get_context_data(**kwargs)
        context['active_nav'] = 'paid_users'

        grants = (TournamentAdFree.objects
                  .filter(active=True, amount__gt=0)
                  .select_related('tournament', 'tournament__owner', 'transaction')
                  .order_by('purchased_at', 'created_at'))

        gifted_ids = set(PremiumGiftSent.objects.values_list('user_id', flat=True))

        customers = {}
        for grant in grants:
            owner = grant.tournament.owner if grant.tournament else None
            # Key on the account when there is one, otherwise the address on
            # the receipt, so a guest checkout still resolves to one customer.
            key = f'u{owner.id}' if owner else f'e{(grant.purchaser_email or "").lower()}'
            if not key.strip('ue'):
                continue

            row = customers.get(key)
            if row is None:
                row = customers[key] = {
                    'user': owner,
                    'email': (owner.email if owner else '') or grant.purchaser_email or '',
                    'name': '',
                    'first_paid': grant.purchased_at or grant.created_at,
                    'last_paid': grant.purchased_at or grant.created_at,
                    'payments': 0,
                    'by_currency': {},
                    'tournaments': [],
                    'gifted': bool(owner and owner.id in gifted_ids),
                }

            row['payments'] += 1
            row['last_paid'] = grant.purchased_at or grant.created_at
            cur = grant.currency or '—'
            row['by_currency'][cur] = row['by_currency'].get(cur, Decimal('0.00')) + (grant.amount or Decimal('0.00'))
            if grant.tournament:
                row['tournaments'].append(grant.tournament)
            if not row['name']:
                txn = grant.transaction
                if txn and (txn.donor_name or '').strip():
                    row['name'] = txn.donor_name.strip()

        # Fill any name still missing, cheaply and only for the rows that need it.
        for row in customers.values():
            if row['name']:
                continue
            email = (row['email'] or '').strip()
            if email:
                txn = (DonationTransaction.objects
                       .filter(donor_email__iexact=email, status=DonationTransaction.Status.PAID)
                       .exclude(donor_name='').order_by('-donated_at').first())
                if txn:
                    row['name'] = txn.donor_name.strip()
                    continue
                bkash = (BkashPaymentRequest.objects
                         .filter(email__iexact=email).exclude(name='')
                         .order_by('-submitted_at').first())
                if bkash:
                    row['name'] = bkash.name.strip()
                    continue
            user = row['user']
            row['name'] = ((user.get_full_name() or '').strip() or (user.username if user else '')) if user else ''

        rows = sorted(customers.values(), key=lambda r: (r['first_paid'] is None, r['first_paid']))
        for row in rows:
            row['totals'] = [{'currency': c, 'amount': a} for c, a in sorted(row['by_currency'].items())]

        totals_by_currency = {}
        for row in rows:
            for cur, amt in row['by_currency'].items():
                totals_by_currency[cur] = totals_by_currency.get(cur, Decimal('0.00')) + amt

        context['customers'] = rows
        context['customer_count'] = len(rows)
        context['payment_count'] = sum(r['payments'] for r in rows)
        context['gifted_count'] = sum(1 for r in rows if r['gifted'])
        context['totals_by_currency'] = [
            {'currency': c, 'amount': a} for c, a in sorted(totals_by_currency.items())
        ]
        context['gift_cap'] = 97
        context['gifts_sent'] = PremiumGiftSent.objects.count()
        return context


class PromoAdSettingsView(SuperuserRequiredMixin, TemplateView):
    """Lets a superuser replace the floating promo ad's HTML/CSS/JS from the
    browser, no deploy required. See analytics.PromoAd and the
    get_custom_promo_ad template tag that components/limited_offer_ad.html
    calls to decide between this and the hardcoded default ad."""
    template_name = 'analytics/promo_ad.html'

    def get_context_data(self, **kwargs):
        from .models import PromoAd
        context = super().get_context_data(**kwargs)
        context['ad'] = PromoAd.get()
        return context

    def post(self, request, *args, **kwargs):
        from .models import PromoAd
        from .templatetags.ads_tags import PROMO_AD_CACHE_KEY

        ad = PromoAd.get()
        ad.html_content = request.POST.get('html_content', '')
        ad.is_active = request.POST.get('is_active') == 'on'
        ad.updated_by = request.user
        ad.save()
        cache.delete(PROMO_AD_CACHE_KEY)

        if ad.is_active and not ad.html_content.strip():
            messages.warning(request, '"Use custom ad" is on but the HTML box is empty, so the '
                                       'site will keep showing the built-in default ad until you '
                                       'add HTML here.')
        else:
            messages.success(request, 'Promo ad settings saved.')
        return redirect('analytics:promo_ad')


class ToggleHomeHiddenView(SuperuserRequiredMixin, View):
    """Hide a tournament from, or put it back on, the home page list.

    Writes ``hidden_from_home`` only. The tournament's own pages are untouched.
    Used by the Hide button on the home page cards (shown to superusers) and by
    the tournaments list here.
    """
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        from django.utils.http import url_has_allowed_host_and_scheme
        nxt = request.POST.get('next') or '/analytics/tournaments/'
        if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            nxt = '/analytics/tournaments/'
        tournament = Tournament.objects.filter(pk=request.POST.get('tournament_id')).first()
        if tournament is None:
            messages.error(request, 'Tournament not found.')
            return redirect(nxt)
        hide = request.POST.get('hide') == '1'
        tournament.hidden_from_home = hide
        tournament.save(update_fields=['hidden_from_home'])
        cache.delete(SHOWCASE_CACHE_KEY)
        logger.info('Tournament %s hidden_from_home set to %s by %s', tournament.slug, hide, request.user)
        if hide:
            messages.success(request, f'"{tournament.name}" is hidden from the home page. '
                                      f'Undo it under Analytics → Tournaments → "Hidden from home".')
        else:
            messages.success(request, f'"{tournament.name}" is back on the home page list.')
        return redirect(nxt)


class ToggleTournamentShowcaseView(SuperuserRequiredMixin, View):
    """Flip whether one tournament is featured on the home page.

    POST only, so it is CSRF-protected and cannot be triggered by a crawler
    following a link.

    Writes ``is_publicly_listed`` and nothing else. ``is_listed`` — which
    decides whether a stranger may *read* the tournament — is governed by the
    existing visibility feature and is deliberately not touched here, in either
    direction. One button, one flag.

    That does mean a tournament can be featured while still being unreadable by
    anonymous visitors, which is a broken link on the front page. Rather than
    quietly fixing that by writing a flag this view does not own, it is surfaced
    as a warning on save and flagged in the list, so whoever featured it can
    decide.
    """
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        tournament = Tournament.objects.filter(pk=request.POST.get('tournament_id')).first()
        if tournament is None:
            messages.error(request, 'Tournament not found.')
            return redirect(request.POST.get('next') or '/analytics/tournaments/')

        if tournament.is_demo:
            messages.error(
                request,
                f'"{tournament.name}" is a demo tournament and cannot be '
                f'featured — it will be deleted within hours.')
            return redirect(request.POST.get('next') or '/analytics/tournaments/')

        show = request.POST.get('show') == '1'
        tournament.is_publicly_listed = show
        # Only this field. is_listed belongs to the visibility feature.
        tournament.save(update_fields=['is_publicly_listed'])

        # The showcase query and the navbar both cache; without this the change
        # does not appear for up to two minutes and looks like it failed.
        cache.delete(f'{tournament.slug}_object')
        cache.delete(SHOWCASE_CACHE_KEY)

        logger.info('Tournament %s showcase set to %s by %s',
                    tournament.slug, show, request.user)
        if show:
            messages.success(request, f'"{tournament.name}" is now featured on the home page.')
            if not tournament.is_listed:
                # Not fixed automatically: is_listed is not this view's to write.
                messages.warning(
                    request,
                    f'Note: "{tournament.name}" is not publicly viewable '
                    f'(is_listed is off), so visitors following the home-page '
                    f'link will not be able to open it. Turn on public '
                    f'visibility for the tournament separately.')
        else:
            messages.success(request, f'"{tournament.name}" is no longer featured.')

        return redirect(request.POST.get('next') or '/analytics/tournaments/')


class BkashRequestsView(SuperuserRequiredMixin, TemplateView):
    """Review queue for manual bKash payment claims.

    Approving mints a single-use promo code and emails it to the address on the
    request. This is the only thing in the system that creates a promo code, so
    every code traces back to a payment a human said they had verified.
    """
    template_name = 'analytics/bkash_requests.html'

    def get_context_data(self, **kwargs):
        from donations.models import BkashPaymentRequest

        context = super().get_context_data(**kwargs)
        context['active_nav'] = 'bkash'

        status = (self.request.GET.get('status') or 'pending').strip()
        query = (self.request.GET.get('q') or '').strip()

        requests_qs = (BkashPaymentRequest.objects
                       .select_related('reviewed_by', 'club')
                       .prefetch_related('promo_codes')
                       .order_by('-submitted_at'))
        if status in dict(BkashPaymentRequest.Status.choices):
            requests_qs = requests_qs.filter(status=status)
        if query:
            requests_qs = requests_qs.filter(
                Q(email__icontains=query)
                | Q(name__icontains=query)
                | Q(phone__icontains=query)
                | Q(transaction_id__icontains=query))

        context['requests'] = requests_qs[:200]
        context['status'] = status
        context['query'] = query
        context['status_choices'] = BkashPaymentRequest.Status.choices
        context['pending_count'] = BkashPaymentRequest.objects.filter(
            status=BkashPaymentRequest.Status.PENDING).count()
        context['bkash_number'] = getattr(settings, 'BKASH_PERSONAL_NUMBER', '')
        try:
            from donations.plans import bkash_amount_bdt
            context['amount_bdt'] = bkash_amount_bdt()
            context['club_amount_bdt'] = bkash_amount_bdt('club')
        except ImportError:
            context['amount_bdt'] = getattr(settings, 'BKASH_AMOUNT_BDT', 510)
        return context

    def post(self, request, *args, **kwargs):
        from donations.models import BkashPaymentRequest

        request_id = request.POST.get('request_id')
        action = request.POST.get('action')
        note = (request.POST.get('review_note') or '').strip()

        bkash_request = BkashPaymentRequest.objects.filter(pk=request_id).first()
        if bkash_request is None:
            messages.error(request, 'Request not found.')
            return redirect('/analytics/bkash/')

        if not bkash_request.is_pending:
            # Guards the double-click and the stale tab: approving twice would
            # mint a second code against one payment.
            messages.warning(
                request,
                f'Request {bkash_request.transaction_id} was already '
                f'{bkash_request.status}; nothing changed.')
            return redirect('/analytics/bkash/')

        if action == 'approve':
            self._approve(request, bkash_request, note)
        elif action == 'reject':
            self._reject(request, bkash_request, note)
        else:
            messages.error(request, 'Unknown action.')

        return redirect('/analytics/bkash/')

    @staticmethod
    def _approve(request, bkash_request, note):
        from donations.models import BkashPaymentRequest, PromoCode

        if getattr(bkash_request, 'plan', 'pro') == 'club':
            # Club by bKash: approval activates (or renews) the club for a year. No code.
            club = bkash_request.club
            if club is None:
                messages.error(request, 'This Club payment has no club attached. Activate it by hand from Clubs.')
                return
            from donations.plans import activate_club
            with db_transaction.atomic():
                bkash_request.status = BkashPaymentRequest.Status.APPROVED
                bkash_request.review_note = note
                bkash_request.reviewed_by = request.user
                bkash_request.reviewed_at = timezone.now()
                bkash_request.save(update_fields=['status', 'review_note', 'reviewed_by', 'reviewed_at'])
                # amount=None: Club.amount is USD (Lemon Squeezy); this payment's BDT stays on the request.
                activate_club(club, order_id='bkash:' + bkash_request.transaction_id)
            try:
                from portal.clubs import notify_club_paid
                notify_club_paid(club)
            except Exception:
                logger.exception('Club welcome email failed after bKash approval #%s', bkash_request.pk)
            logger.info('bKash request #%s approved by %s; club #%s active until %s',
                        bkash_request.pk, request.user, club.pk, club.expires_at)
            messages.success(request, f'Approved. {club.name} is active until {club.expires_at:%d %B %Y}.')
            return

        code = PromoCode.generate_code()
        if code is None:
            logger.error('Could not generate a unique promo code for bKash request #%s',
                         bkash_request.pk)
            messages.error(request, 'Could not generate a promo code. Try again.')
            return

        # One transaction: a code that exists while the request still reads
        # "pending" invites a second approval and a second code for one payment.
        with db_transaction.atomic():
            promo = PromoCode.objects.create(
                code=code,
                request=bkash_request,
                issued_to_email=bkash_request.email,
            )
            bkash_request.status = BkashPaymentRequest.Status.APPROVED
            bkash_request.review_note = note
            bkash_request.reviewed_by = request.user
            bkash_request.reviewed_at = timezone.now()
            bkash_request.save(update_fields=[
                'status', 'review_note', 'reviewed_by', 'reviewed_at'])

        sent = _email_promo_code(promo, bkash_request)
        logger.info('bKash request #%s approved by %s; promo %s issued to %s (emailed=%s)',
                    bkash_request.pk, request.user, promo.code, promo.issued_to_email, sent)

        if sent:
            messages.success(
                request, f'Approved. Promo code {promo.code} emailed to '
                         f'{bkash_request.email}.')
        else:
            # The code exists and works either way — say so, with the code, so
            # it can be passed on by hand rather than silently lost.
            messages.warning(
                request, f'Approved and promo code {promo.code} created, but the '
                         f'email to {bkash_request.email} failed. Send it manually.')

    @staticmethod
    def _reject(request, bkash_request, note):
        from donations.models import BkashPaymentRequest

        bkash_request.status = BkashPaymentRequest.Status.REJECTED
        bkash_request.review_note = note
        bkash_request.reviewed_by = request.user
        bkash_request.reviewed_at = timezone.now()
        bkash_request.save(update_fields=[
            'status', 'review_note', 'reviewed_by', 'reviewed_at'])
        logger.info('bKash request #%s rejected by %s (%s)',
                    bkash_request.pk, request.user, note or 'no reason given')

        if bkash_request.email:
            try:
                send_mail(
                    subject='About your NekoTab bKash payment',
                    message=(
                        f"Hi {bkash_request.name},\n\n"
                        f"We couldn't verify the bKash payment with transaction ID "
                        f"{bkash_request.transaction_id}.\n\n"
                        + (f"Note from our team: {note}\n\n" if note else "")
                        + "If you believe this is a mistake, reply to this email with "
                          "a screenshot of the bKash confirmation and we'll take "
                          "another look.\n\nThe NekoTab Team\n"
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[bkash_request.email],
                    fail_silently=True,
                )
            except Exception:
                logger.exception('Could not send bKash rejection email for #%s',
                                 bkash_request.pk)

        messages.success(request, f'Rejected {bkash_request.transaction_id}.')


def _email_promo_code(promo, bkash_request):
    """Email a promo code to the payer. Returns True if it was accepted.

    The return value matters: the code has already been created and the
    request already marked approved, so a mail failure must be reported to the
    reviewer rather than swallowed — otherwise somebody has paid, the system
    thinks they were served, and they never receive anything.
    """
    try:
        from django.core.mail import EmailMultiAlternatives
        from django.template.loader import render_to_string

        base = getattr(settings, 'SITE_BASE_URL', 'https://nekotab.com').rstrip('/')
        context = {
            'promo': promo,
            'code': promo.code,
            'name': bkash_request.name,
            'site_base_url': base,
            'create_url': f'{base}/create/',
            'amount': bkash_request.amount,
            'currency': bkash_request.currency,
            'transaction_id': bkash_request.transaction_id,
        }
        message = EmailMultiAlternatives(
            subject='Your NekoTab promo code',
            body=render_to_string('donations/email/promo_code.txt', context),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[bkash_request.email],
        )
        message.attach_alternative(
            render_to_string('donations/email/promo_code.html', context), 'text/html')
        return bool(message.send(fail_silently=False))
    except Exception:
        logger.exception('Could not email promo code %s to %s',
                         promo.code, bkash_request.email)
        return False


class LiveVisitorsAPIView(SuperuserRequiredMixin, View):
    """API endpoint for real-time visitor count."""
    
    def get(self, request):
        ActiveSession.cleanup_stale()
        sessions = ActiveSession.objects.exclude(current_path='/health/').select_related('user')
        total_count = sessions.count()

        return JsonResponse({
            'count': total_count,
            'visitors': [
                {
                    'path': s.current_path,
                    'country': s.country,
                    'city': s.city,
                    'user': s.user.username if s.user else None,
                    'duration': str(timezone.now() - s.started_at).split('.')[0],
                }
                for s in sessions[:20]
            ]
        })


class TrafficChartAPIView(SuperuserRequiredMixin, View):
    """API endpoint for traffic chart data."""
    
    def get(self, request):
        period = request.GET.get('period', '24h')
        
        if period == '24h':
            since = timezone.now() - timedelta(hours=24)
            data = PageView.objects.filter(
                timestamp__gte=since
            ).annotate(
                period=TruncHour('timestamp')
            ).values('period').annotate(
                count=Count('id')
            ).order_by('period')
            labels = [d['period'].strftime('%H:%M') for d in data]
        elif period == '7d':
            since = timezone.now() - timedelta(days=7)
            data = PageView.objects.filter(
                timestamp__gte=since
            ).annotate(
                period=TruncDate('timestamp')
            ).values('period').annotate(
                count=Count('id')
            ).order_by('period')
            labels = [str(d['period']) for d in data]
        else:  # 30d
            since = timezone.now() - timedelta(days=30)
            data = PageView.objects.filter(
                timestamp__gte=since
            ).annotate(
                period=TruncDate('timestamp')
            ).values('period').annotate(
                count=Count('id')
            ).order_by('period')
            labels = [str(d['period']) for d in data]
        
        return JsonResponse({
            'labels': labels,
            'data': [d['count'] for d in data]
        })


class ExportUsersView(SuperuserRequiredMixin, View):
    """Export all users with emails as CSV (POST only for CSRF protection)."""

    def post(self, request):
        import csv
        from django.http import HttpResponse

        logger.info("User export triggered by %s from %s",
                    request.user.username, request.META.get('REMOTE_ADDR'))

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="nekotab_users.csv"'

        writer = csv.writer(response)
        writer.writerow(['Username', 'Email', 'First Name', 'Last Name', 'Date Joined', 'Last Login', 'Is Active', 'Is Staff', 'Is Superuser'])

        for user in User.objects.all().iterator():
            writer.writerow([
                user.username,
                user.email,
                user.first_name,
                user.last_name,
                user.date_joined.strftime('%Y-%m-%d %H:%M') if user.date_joined else '',
                user.last_login.strftime('%Y-%m-%d %H:%M') if user.last_login else '',
                'Yes' if user.is_active else 'No',
                'Yes' if user.is_staff else 'No',
                'Yes' if user.is_superuser else 'No',
            ])
        
        return response


# ---------------------------------------------------------------------------
# Database Usage Analytics
# ---------------------------------------------------------------------------

DB_USAGE_CACHE_KEY = 'analytics_db_usage_v1'
DB_USAGE_CACHE_TTL = 60 * 15  # 15 minutes


def _get_db_usage_data():
    """Compute per-tournament database usage metrics.

    Returns a dict with keys:
        tournaments  – list of per-tournament dicts, sorted by total_rows desc
        totals       – aggregate totals across all tournaments
        db_size      – overall database size info (or None)
        cached_at    – ISO timestamp of when the data was generated
    """
    from draw.models import Debate, DebateTeam
    from adjallocation.models import DebateAdjudicator
    from participants.models import Team, Speaker, Adjudicator

    all_tournaments = Tournament.objects.all().order_by('id')
    tournament_map = {t.id: t for t in all_tournaments}
    tournament_ids = list(tournament_map.keys())

    # ------------------------------------------------------------------
    # Row counts grouped by tournament
    # ------------------------------------------------------------------

    # Direct FK to tournament
    teams_by_t = dict(
        Team.objects.filter(tournament_id__in=tournament_ids)
        .values('tournament_id')
        .annotate(count=Count('id'))
        .values_list('tournament_id', 'count')
    )
    # Speaker → Team → Tournament
    speakers_by_t = dict(
        Speaker.objects.filter(team__tournament_id__in=tournament_ids)
        .values('team__tournament_id')
        .annotate(count=Count('id'))
        .values_list('team__tournament_id', 'count')
    )
    # Adjudicator direct FK (nullable — count only those with tournament)
    adjs_by_t = dict(
        Adjudicator.objects.filter(tournament_id__in=tournament_ids)
        .values('tournament_id')
        .annotate(count=Count('id'))
        .values_list('tournament_id', 'count')
    )
    # Round → Tournament
    rounds_by_t = dict(
        Round.objects.filter(tournament_id__in=tournament_ids)
        .values('tournament_id')
        .annotate(count=Count('id'))
        .values_list('tournament_id', 'count')
    )
    # Debate → Round → Tournament
    debates_by_t = dict(
        Debate.objects.filter(round__tournament_id__in=tournament_ids)
        .values('round__tournament_id')
        .annotate(count=Count('id'))
        .values_list('round__tournament_id', 'count')
    )
    # BallotSubmission → Debate → Round → Tournament
    ballots_by_t = dict(
        BallotSubmission.objects.filter(debate__round__tournament_id__in=tournament_ids)
        .values('debate__round__tournament_id')
        .annotate(count=Count('id'))
        .values_list('debate__round__tournament_id', 'count')
    )
    # DebateTeam → Debate → Round → Tournament
    debate_teams_by_t = dict(
        DebateTeam.objects.filter(debate__round__tournament_id__in=tournament_ids)
        .values('debate__round__tournament_id')
        .annotate(count=Count('id'))
        .values_list('debate__round__tournament_id', 'count')
    )
    # DebateAdjudicator → Debate → Round → Tournament
    debate_adjs_by_t = dict(
        DebateAdjudicator.objects.filter(debate__round__tournament_id__in=tournament_ids)
        .values('debate__round__tournament_id')
        .annotate(count=Count('id'))
        .values_list('debate__round__tournament_id', 'count')
    )

    # Last activity: latest ballot timestamp per tournament
    last_activity_by_t = dict(
        BallotSubmission.objects.filter(debate__round__tournament_id__in=tournament_ids)
        .values('debate__round__tournament_id')
        .annotate(last=Max('timestamp'))
        .values_list('debate__round__tournament_id', 'last')
    )

    # ------------------------------------------------------------------
    # Estimate bytes per table (Postgres only, graceful fallback)
    # ------------------------------------------------------------------
    table_sizes = {}  # table_name → total bytes
    table_total_rows = {}  # table_name → total row count
    can_estimate_bytes = False

    if connection.vendor == 'postgresql':
        TABLE_NAMES = [
            'participants_team', 'participants_speaker', 'participants_adjudicator',
            'tournaments_round', 'draw_debate', 'results_ballotsubmission',
            'draw_debateteam', 'adjallocation_debateadjudicator',
        ]
        try:
            with connection.cursor() as cursor:
                for tbl in TABLE_NAMES:
                    cursor.execute(
                        "SELECT pg_total_relation_size(%s), "
                        "(SELECT COUNT(*) FROM {}) ".format(tbl),  # noqa: S608
                        [tbl],
                    )
                    row = cursor.fetchone()
                    if row:
                        table_sizes[tbl] = row[0] or 0
                        table_total_rows[tbl] = row[1] or 0
            can_estimate_bytes = True
        except Exception:
            can_estimate_bytes = False

    # Model → (table_name, by_t_dict)
    MODEL_MAP = [
        ('teams', 'participants_team', teams_by_t),
        ('speakers', 'participants_speaker', speakers_by_t),
        ('adjudicators', 'participants_adjudicator', adjs_by_t),
        ('rounds', 'tournaments_round', rounds_by_t),
        ('debates', 'draw_debate', debates_by_t),
        ('ballots', 'results_ballotsubmission', ballots_by_t),
        ('debate_teams', 'draw_debateteam', debate_teams_by_t),
        ('debate_adjs', 'adjallocation_debateadjudicator', debate_adjs_by_t),
    ]

    # ------------------------------------------------------------------
    # Build per-tournament breakdown
    # ------------------------------------------------------------------
    results = []
    grand_total_rows = 0
    grand_total_bytes = 0

    for tid, t in tournament_map.items():
        breakdown = {}
        total_rows = 0
        total_bytes = 0.0

        for label, table_name, by_t in MODEL_MAP:
            row_count = by_t.get(tid, 0)
            breakdown[label] = {'rows': row_count}
            total_rows += row_count

            if can_estimate_bytes and table_total_rows.get(table_name, 0) > 0:
                share = row_count / table_total_rows[table_name]
                est_bytes = share * table_sizes[table_name]
                breakdown[label]['bytes'] = int(est_bytes)
                total_bytes += est_bytes
            else:
                breakdown[label]['bytes'] = None

        impact_score = total_rows + (total_bytes / 1024 if total_bytes else 0)

        results.append({
            'id': t.id,
            'slug': t.slug,
            'name': t.name,
            'active': t.active,
            'total_rows': total_rows,
            'total_bytes': int(total_bytes) if can_estimate_bytes else None,
            'total_mb': round(total_bytes / (1024 * 1024), 2) if can_estimate_bytes else None,
            'impact_score': round(impact_score, 1),
            'breakdown': breakdown,
            'last_activity': last_activity_by_t.get(tid),
        })

        grand_total_rows += total_rows
        grand_total_bytes += total_bytes

    results.sort(key=lambda r: r['total_rows'], reverse=True)

    # ------------------------------------------------------------------
    # Overall DB size (Postgres only)
    # ------------------------------------------------------------------
    db_size = None
    if connection.vendor == 'postgresql':
        try:
            with connection.cursor() as cursor:
                db_name = settings.DATABASES['default']['NAME']
                cursor.execute("SELECT pg_database_size(%s)", [db_name])
                raw = cursor.fetchone()[0]
                db_size = {
                    'bytes': raw,
                    'mb': round(raw / (1024 * 1024), 2),
                    'gb': round(raw / (1024 * 1024 * 1024), 3),
                }
        except Exception:
            pass

    return {
        'tournaments': results,
        'totals': {
            'rows': grand_total_rows,
            'bytes': int(grand_total_bytes) if can_estimate_bytes else None,
            'mb': round(grand_total_bytes / (1024 * 1024), 2) if can_estimate_bytes else None,
            'tournament_count': len(results),
        },
        'db_size': db_size,
        'can_estimate_bytes': can_estimate_bytes,
        'cached_at': timezone.now().isoformat(),
    }


class DbUsageView(SuperuserRequiredMixin, TemplateView):
    """Per-tournament database usage analytics."""
    template_name = 'analytics/db_usage.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Try cache first
        data = cache.get(DB_USAGE_CACHE_KEY)
        if data is None:
            data = _get_db_usage_data()
            cache.set(DB_USAGE_CACHE_KEY, data, DB_USAGE_CACHE_TTL)

        # Apply filters
        tournaments = data['tournaments']

        status_filter = self.request.GET.get('status', '')
        if status_filter == 'active':
            tournaments = [t for t in tournaments if t['active']]
        elif status_filter == 'inactive':
            tournaments = [t for t in tournaments if not t['active']]

        search = self.request.GET.get('search', '').strip().lower()
        if search:
            tournaments = [
                t for t in tournaments
                if search in t['slug'].lower() or search in t['name'].lower()
            ]

        top_n = self.request.GET.get('top', '')
        if top_n and top_n.isdigit():
            tournaments = tournaments[:int(top_n)]

        context.update({
            'usage_data': tournaments,
            'totals': data['totals'],
            'db_size': data['db_size'],
            'can_estimate_bytes': data['can_estimate_bytes'],
            'cached_at': data['cached_at'],
            'search': self.request.GET.get('search', ''),
            'status': status_filter,
            'top': top_n,
        })
        return context


class RefreshDbUsageCacheView(SuperuserRequiredMixin, View):
    """Clear DB usage cache and redirect back."""

    def post(self, request):
        cache.delete(DB_USAGE_CACHE_KEY)
        return redirect('analytics:db_usage')


class DeleteTournamentsView(SuperuserRequiredMixin, View):
    """Hard-delete one or more tournaments and log the audit trail."""

    def post(self, request):
        from django.core.mail import send_mail
        from django.db import transaction as db_transaction
        from retention.engine import _clear_protect_refs, _clear_caches, _snapshot_counts, _owner_info
        from retention.models import TournamentDeletionLog

        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

        raw_ids = body.get('tournament_ids', [])
        if not raw_ids or not isinstance(raw_ids, list):
            return JsonResponse({'error': 'tournament_ids must be a non-empty list.'}, status=400)

        # Sanitise to ints
        try:
            tournament_ids = [int(tid) for tid in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({'error': 'All tournament_ids must be integers.'}, status=400)

        tournaments = Tournament.objects.filter(id__in=tournament_ids)
        if not tournaments.exists():
            return JsonResponse({'error': 'No matching tournaments found.'}, status=404)

        deleted = []
        failed = []

        for t in tournaments:
            owner_email, owner_username = _owner_info(t)
            counts = _snapshot_counts(t)
            slug = t.slug
            tid = t.id
            name = t.name

            try:
                with db_transaction.atomic():
                    _clear_protect_refs(t)
                    _clear_caches(t)
                    t.delete()

                TournamentDeletionLog.objects.create(
                    tournament_id=tid, slug=slug, name=name,
                    owner_email=owner_email, owner_username=owner_username,
                    status=TournamentDeletionLog.Status.DELETED,
                    **counts,
                )
                deleted.append({'id': tid, 'slug': slug, 'name': name})
                logger.info("Dashboard hard-delete: %s (id=%d) by %s",
                            slug, tid, request.user.username)

                # Notify the owner via email
                if owner_email:
                    try:
                        send_mail(
                            f'[NekoTab] Tournament "{name}" has been deleted',
                            f'Hi {owner_username or "there"},\n\n'
                            f'Your tournament "{name}" ({slug}) has been permanently '
                            f'deleted by an administrator ({request.user.username}).\n\n'
                            f'Summary at time of deletion:\n'
                            f'  Teams: {counts["team_count"]}\n'
                            f'  Rounds: {counts["round_count"]}\n'
                            f'  Debates: {counts["debate_count"]}\n\n'
                            f'If you believe this was done in error, please contact '
                            f'the site administrator.\n\n'
                            f'— NekoTab',
                            settings.DEFAULT_FROM_EMAIL,
                            [owner_email],
                            fail_silently=True,
                        )
                    except Exception:
                        logger.exception("Failed to send deletion email for %s to %s",
                                         slug, owner_email)

            except Exception as exc:
                logger.exception("Failed to delete tournament %s (id=%d)", slug, tid)
                TournamentDeletionLog.objects.create(
                    tournament_id=tid, slug=slug, name=name,
                    owner_email=owner_email, owner_username=owner_username,
                    status=TournamentDeletionLog.Status.FAILED,
                    error_message=str(exc),
                    **counts,
                )
                failed.append({'id': tid, 'slug': slug, 'error': 'Deletion failed. Check server logs for details.'})

        # Bust the DB-usage cache so refreshed data appears immediately
        cache.delete(DB_USAGE_CACHE_KEY)

        return JsonResponse({
            'deleted': deleted,
            'failed': failed,
            'deleted_count': len(deleted),
            'failed_count': len(failed),
        })


class DeleteUsersView(SuperuserRequiredMixin, View):
    """Hard-delete one or more users. Superusers cannot be deleted."""

    def post(self, request):
        from django.db import transaction as db_transaction

        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

        raw_ids = body.get('user_ids', [])
        if not raw_ids or not isinstance(raw_ids, list):
            return JsonResponse({'error': 'user_ids must be a non-empty list.'}, status=400)

        try:
            user_ids = [int(uid) for uid in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({'error': 'All user_ids must be integers.'}, status=400)

        # Never allow deleting the requesting user or any superuser
        users = User.objects.filter(id__in=user_ids)
        if not users.exists():
            return JsonResponse({'error': 'No matching users found.'}, status=404)

        deleted = []
        skipped = []
        failed = []

        for u in users:
            if u.id == request.user.id:
                skipped.append({'id': u.id, 'username': u.username, 'reason': 'Cannot delete yourself.'})
                continue
            if u.is_superuser:
                skipped.append({'id': u.id, 'username': u.username, 'reason': 'Cannot delete a superuser.'})
                continue

            uid = u.id
            username = u.username
            email = u.email

            try:
                with db_transaction.atomic():
                    u.delete()
                deleted.append({'id': uid, 'username': username, 'email': email})
                logger.info("User deleted: %s (id=%d) by %s", username, uid, request.user.username)
            except Exception as exc:
                logger.exception("Failed to delete user %s (id=%d)", username, uid)
                failed.append({'id': uid, 'username': username, 'error': str(exc)})

        return JsonResponse({
            'deleted': deleted,
            'skipped': skipped,
            'failed': failed,
            'deleted_count': len(deleted),
            'skipped_count': len(skipped),
            'failed_count': len(failed),
        })


# ==============================================================================
# Motion Bank — Bulk CSV Upload (superuser only)
# ==============================================================================

class MotionBulkUploadView(SuperuserRequiredMixin, View):
    """Accept a CSV file and bulk-create MotionEntry records in the motion bank.

    Expected CSV columns (header row required):
      text, format, tournament_name, year, region, round_info, info_slide, difficulty

    Only 'text' is strictly required. All others are optional and will use
    sensible defaults if omitted or blank.
    """

    ALLOWED_FORMATS = {c.value for c in MotionEntry.MotionFormat}
    FORMAT_DISPLAY = {c.value: c.label for c in MotionEntry.MotionFormat}

    def post(self, request):
        csv_file = request.FILES.get('csv_file')
        if not csv_file:
            messages.error(request, 'Please select a CSV file to upload.')
            return redirect('analytics:dashboard')

        if not csv_file.name.endswith('.csv'):
            messages.error(request, 'Only .csv files are accepted.')
            return redirect('analytics:dashboard')

        try:
            decoded = csv_file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            messages.error(request, 'CSV file must be UTF-8 encoded.')
            return redirect('analytics:dashboard')

        reader = csv.DictReader(io.StringIO(decoded))
        if 'text' not in (reader.fieldnames or []):
            messages.error(request, 'CSV must have a "text" column.')
            return redirect('analytics:dashboard')

        created = 0
        skipped = 0
        errors = []

        for i, row in enumerate(reader, start=2):  # row 1 is header
            text = row.get('text', '').strip()
            if not text:
                skipped += 1
                continue

            fmt = row.get('format', 'bp').strip().lower()
            if fmt not in self.ALLOWED_FORMATS:
                fmt = 'bp'

            year_raw = row.get('year', '').strip()
            try:
                year = int(year_raw) if year_raw else None
            except ValueError:
                year = None

            difficulty_raw = row.get('difficulty', '3').strip()
            try:
                difficulty = int(difficulty_raw)
                if difficulty not in range(1, 6):
                    difficulty = 3
            except ValueError:
                difficulty = 3

            # Build a unique slug from the first 80 chars of text
            base_slug = slugify(text[:80])
            slug = base_slug
            suffix = 1
            while MotionEntry.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{suffix}"
                suffix += 1

            try:
                MotionEntry.objects.create(
                    text=text,
                    slug=slug,
                    format=fmt,
                    tournament_name=row.get('tournament_name', '').strip()[:200],
                    year=year,
                    region=row.get('region', '').strip()[:100],
                    round_info=row.get('round_info', '').strip()[:100],
                    info_slide=row.get('info_slide', '').strip(),
                    difficulty=difficulty,
                )
                created += 1
            except Exception as exc:
                errors.append(f"Row {i}: {exc}")

        if errors:
            messages.warning(
                request,
                f'Imported {created} motions, skipped {skipped} blank rows, '
                f'{len(errors)} errors: ' + '; '.join(errors[:3]),
            )
        else:
            messages.success(
                request,
                f'Successfully imported {created} motions to the Motion Bank'
                + (f' ({skipped} blank rows skipped).' if skipped else '.'),
            )

        return redirect('analytics:dashboard')


# =============================================================================
# Tournament Motion Harvest — push hosted-tournament motions to the motion bank
# =============================================================================

class TournamentMotionsView(SuperuserRequiredMixin, TemplateView):
    """List all DB-backed tournament motions; show which are already in the bank."""
    template_name = 'analytics/tournament_motions.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from motions.models import Motion
        from django.db.models import Exists, OuterRef
        import collections

        already_banked = MotionEntry.objects.filter(internal_motion=OuterRef('pk'))
        motions_qs = (
            Motion.objects
            .select_related('tournament')
            .prefetch_related('rounds')
            .annotate(in_bank=Exists(already_banked))
            .order_by('-tournament__id', 'id')
        )

        grouped = collections.OrderedDict()
        for m in motions_qs:
            tid = m.tournament_id
            if tid not in grouped:
                grouped[tid] = {'tournament': m.tournament, 'motions': []}
            year = None
            round_names = []
            for r in m.rounds.all():
                round_names.append(r.name)
                if year is None and getattr(r, 'starts_at', None):
                    year = r.starts_at.year
            grouped[tid]['motions'].append({
                'id': m.id,
                'text': m.text,
                'info_slide': m.info_slide or '',
                'reference': m.reference,
                'rounds': round_names,
                'in_bank': m.in_bank,
                'year': year,
            })

        tournament_groups = list(grouped.values())
        context['tournament_groups'] = tournament_groups
        context['total_pending'] = sum(
            sum(1 for m in g['motions'] if not m['in_bank']) for g in tournament_groups
        )
        context['total_banked'] = sum(
            sum(1 for m in g['motions'] if m['in_bank']) for g in tournament_groups
        )
        return context


class PushMotionToBankView(SuperuserRequiredMixin, View):
    """POST {motion_ids: [int, ...]} — push tournament motions into the flat-file motion bank."""

    _FORMAT_MAP = {
        'bp':     ('bp', 'BP'),
        'ap':     ('ap', 'Asians/Australs'),
        'wsdc':   ('wsdc', 'World Schools'),
        'pf':     ('pf', 'Public Forum'),
        'ld':     ('ld', 'Lincoln-Douglas'),
        'policy': ('policy', 'Policy'),
        'cp':     ('cp', 'BP'),
    }

    @staticmethod
    def _detect_motion_type(text):
        t = text.strip().upper()
        if t.startswith('THBT ') or t.startswith('THIS HOUSE BELIEVES THAT '):
            return 'thbt'
        if t.startswith('THW ') or t.startswith('THIS HOUSE WOULD '):
            return 'thw'
        if t.startswith('THR ') or t.startswith('THIS HOUSE REGRETS '):
            return 'thr'
        if t.startswith('THS ') or t.startswith('THIS HOUSE SUPPORTS '):
            return 'ths'
        if t.startswith('THB ') or t.startswith('THIS HOUSE BELIEVES '):
            return 'thb'
        if t.startswith('RESOLVED:') or t.startswith('RESOLVED '):
            return 'policy'
        return 'thbt'

    def post(self, request):
        import uuid as uuid_mod
        import datetime as dt
        from motions.models import Motion
        from django.utils.text import slugify
        from motionbank.views import _MOTIONS_CACHE, _MOTIONS_SEO_CACHE

        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        raw_ids = body.get('motion_ids', [])
        if not raw_ids or not isinstance(raw_ids, list):
            return JsonResponse({'error': 'motion_ids must be a non-empty list'}, status=400)
        try:
            motion_ids = [int(mid) for mid in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({'error': 'All motion_ids must be integers'}, status=400)

        motions = (
            Motion.objects
            .select_related('tournament')
            .prefetch_related('rounds')
            .filter(id__in=motion_ids)
        )
        if not motions.exists():
            return JsonResponse({'error': 'No matching motions found'}, status=404)

        pushed = []
        skipped = []
        new_json_entries = []

        for motion in motions:
            if MotionEntry.objects.filter(internal_motion=motion).exists():
                skipped.append({'id': motion.id, 'reason': 'Already in bank'})
                continue

            # Detect debate format from tournament preferences (fallback BP)
            fmt_code, fmt_style = 'bp', 'BP'
            try:
                pref_rules = motion.tournament.preferences.get_by_name('debate_rules')
                if pref_rules and pref_rules.value in self._FORMAT_MAP:
                    fmt_code, fmt_style = self._FORMAT_MAP[pref_rules.value]
            except Exception:
                pass

            motion_type = self._detect_motion_type(motion.text)

            # Year and round names from associated rounds
            year = None
            round_names = []
            for r in motion.rounds.all():
                round_names.append(r.name)
                if year is None and getattr(r, 'starts_at', None):
                    year = r.starts_at.year

            # Build unique slug
            base_slug = slugify(motion.text[:80]) or slugify(motion.reference[:80]) or 'motion'
            slug = base_slug
            counter = 1
            while MotionEntry.objects.filter(slug=slug).exists():
                slug = f'{base_slug}-{counter}'
                counter += 1

            entry = MotionEntry.objects.create(
                text=motion.text,
                slug=slug,
                info_slide=motion.info_slide or '',
                format=fmt_code,
                motion_type=motion_type,
                tournament_name=motion.tournament.name,
                year=year,
                round_info=', '.join(round_names),
                source=f'nekotab:{motion.tournament.slug}',
                internal_motion=motion,
                is_approved=True,
                submitted_by=request.user,
            )

            # Build flat-file JSON entry (schema matches motions-version-01.json)
            start_date = f'{year}-01-01T00:00:00+00:00' if year else ''
            json_entry = {
                'id': str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, f'nekotab-motion:{motion.id}')),
                'tournament_id': str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, f'nekotab-tournament:{motion.tournament.id}')),
                'tournament_name': motion.tournament.name,
                'motion': motion.text,
                'infoslide': motion.info_slide or '',
                'untranslated_motion': '',
                'untranslated_infoslide': '',
                'round': ', '.join(round_names),
                'round_type': '',
                'motion_type': motion_type.upper(),
                'types': [],
                'primary_types': [],
                'secondary_types': None,
                'bias': 'neutral',
                'bias_burden_pro': 5, 'bias_burden_opp': 5,
                'bias_ground_pro': 5, 'bias_ground_opp': 5,
                'difficulty_technical': 5, 'difficulty_complexity': 5,
                'difficulty_abstraction': 5, 'difficulty_depth': 5,
                'start_date': start_date,
                'end_date': None,
                'region': '',
                'country': '',
                'city': '',
                'level': 'University',
                'style': fmt_style,
                'tab_url': f'/t/{motion.tournament.slug}/',
                'video_urls': [],
                'adjudicators': None,
                'created_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S+00:00'),
            }
            new_json_entries.append(json_entry)
            pushed.append({'id': motion.id, 'text': motion.text[:80], 'entry_id': entry.id})

        # Append to flat JSON file and bust in-process caches
        if new_json_entries:
            json_path = os.path.join(
                os.path.dirname(settings.BASE_DIR),
                'Motion-Bank',
                'motions-version-01.json',
            )
            try:
                with open(json_path, encoding='utf-8') as f:
                    flat_data = json.load(f)
                flat_data.extend(new_json_entries)
                with open(json_path, 'w', encoding='utf-8') as f:
                    json.dump(flat_data, f, ensure_ascii=False, separators=(',', ':'))
                _MOTIONS_CACHE['data'] = None
                _MOTIONS_SEO_CACHE['context'] = None
                logger.info('Motion Harvest: appended %d entries to flat JSON', len(new_json_entries))
            except Exception:
                logger.exception('Motion Harvest: failed to update flat JSON file')
                # DB entries are still created; don't fail the response

        return JsonResponse({
            'pushed': pushed,
            'skipped': skipped,
            'pushed_count': len(pushed),
            'skipped_count': len(skipped),
        })


# ==============================================================================
# Workspace / Organization Analytics
# ==============================================================================

class WorkspacesListView(SuperuserRequiredMixin, ListView):
    template_name = 'analytics/workspaces_list.html'
    context_object_name = 'orgs'
    paginate_by = 50

    def get_queryset(self):
        from organizations.models import Organization
        from django.db.models import Count
        qs = Organization.objects.annotate(
            membership_count=Count('memberships', distinct=True),
            tournament_count=Count('tournaments', distinct=True),
            form_count=Count('forms', distinct=True),
        ).order_by('-id')
        search = self.request.GET.get('search', '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(slug__icontains=search))
        status = self.request.GET.get('status', '')
        if status == 'workspace_on':
            qs = qs.filter(is_workspace_enabled=True)
        elif status == 'workspace_off':
            qs = qs.filter(is_workspace_enabled=False)
        elif status == 'inactive':
            qs = qs.filter(is_active=False)
        elif status == 'active':
            qs = qs.filter(is_active=True)
        return qs

    def get_context_data(self, **kwargs):
        from organizations.models import Organization
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['status'] = self.request.GET.get('status', '')
        context['total_orgs'] = Organization.objects.count()
        context['workspace_enabled_count'] = Organization.objects.filter(is_workspace_enabled=True).count()
        context['active_count'] = Organization.objects.filter(is_active=True).count()
        context['inactive_count'] = Organization.objects.filter(is_active=False).count()
        context['workspace_disabled_count'] = Organization.objects.filter(is_active=True, is_workspace_enabled=False).count()
        context['active_nav'] = 'workspaces'
        return context


class EnableWorkspaceView(SuperuserRequiredMixin, View):
    def post(self, request, org_id):
        from django.core.cache import cache
        from organizations.models import Organization
        try:
            org = Organization.objects.get(id=org_id)
        except Organization.DoesNotExist:
            return JsonResponse({'error': 'Organization not found.'}, status=404)
        org.is_active = True
        org.is_workspace_enabled = True
        org.deactivation_reason = ''
        org.save(update_fields=['is_active', 'is_workspace_enabled', 'deactivation_reason'])
        # Bust SubdomainTenantMiddleware caches so the subdomain resolves immediately
        cache.delete(f"org_obj_{org.slug}")
        cache.delete(f"org_obj_{org.slug.lower()}")
        cache.delete(f"tenant_type_{org.slug}")
        cache.delete(f"tenant_type_{org.slug.lower()}")
        logger.info("Workspace enabled: org=%s (id=%d) by superuser=%s", org.slug, org.id, request.user.username)
        return JsonResponse({'ok': True, 'org_id': org.id, 'slug': org.slug, 'name': org.name,
                             'is_active': org.is_active, 'is_workspace_enabled': org.is_workspace_enabled})


class EnsureWorkspaceView(SuperuserRequiredMixin, View):
    def post(self, request):
        from organizations.models import Organization, OrganizationMembership
        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON body.'}, status=400)
        email = body.get('email', '').strip()
        if not email:
            return JsonResponse({'error': 'email is required.'}, status=400)
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return JsonResponse({'error': f'No user with email {email}.'}, status=404)
        membership = OrganizationMembership.objects.filter(
            user=user, role=OrganizationMembership.Role.OWNER,
        ).select_related('organization').first()
        if not membership:
            membership = OrganizationMembership.objects.filter(user=user).select_related('organization').first()
        if membership:
            org = membership.organization
            created = False
        else:
            from django.utils.text import slugify as dj_slugify
            base_slug = dj_slugify(user.username or email.split('@')[0])[:60]
            slug = base_slug
            counter = 1
            while Organization.objects.filter(slug=slug).exists():
                slug = f'{base_slug}-{counter}'
                counter += 1
            org = Organization.objects.create(
                name=f"{user.get_full_name() or user.username}'s Organization",
                slug=slug, is_active=True, is_workspace_enabled=True,
            )
            OrganizationMembership.objects.create(
                organization=org, user=user, role=OrganizationMembership.Role.OWNER,
            )
            created = True
        if not org.is_active or not org.is_workspace_enabled:
            org.is_active = True
            org.is_workspace_enabled = True
            org.deactivation_reason = ''
            org.save(update_fields=['is_active', 'is_workspace_enabled', 'deactivation_reason'])
        from django.core.cache import cache
        cache.delete(f"org_obj_{org.slug}")
        cache.delete(f"org_obj_{org.slug.lower()}")
        cache.delete(f"tenant_type_{org.slug}")
        cache.delete(f"tenant_type_{org.slug.lower()}")
        logger.info("EnsureWorkspace: org=%s (id=%d) created=%s by superuser=%s", org.slug, org.id, created, request.user.username)
        return JsonResponse({'ok': True, 'created': created, 'org_id': org.id, 'slug': org.slug,
                             'name': org.name, 'is_active': org.is_active,
                             'is_workspace_enabled': org.is_workspace_enabled,
                             'workspace_url': f'https://{org.slug}.nekotab.com/'})
