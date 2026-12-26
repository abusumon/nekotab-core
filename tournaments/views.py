import json
import logging
from collections import OrderedDict
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldError
from django.db import DatabaseError, models, transaction
from django.db.models import Count, Q
from django.shortcuts import redirect, resolve_url, get_object_or_404
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.mail import EmailMultiAlternatives, send_mail
from django.template.loader import render_to_string
from django.urls import reverse_lazy
from django.utils.html import format_html_join
from django.utils import timezone
from django.utils.timezone import get_current_timezone_name

from users.models import UserPermission
from users.permissions import Permission
from utils.middleware import is_slug_dns_safe
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic.base import TemplateView
from django.views.generic.edit import CreateView, FormView, UpdateView
from django.forms import IntegerField
from django.forms import ModelForm as BaseModelForm

from actionlog.mixins import LogActionMixin
from actionlog.models import ActionLogEntry
from draw.models import Debate
from notifications.models import BulkNotification
from results.models import BallotSubmission
from results.prefetch import populate_confirmed_ballots
from tournaments.models import Round
from users.permissions import has_permission, Permission
from utils.misc import build_tournament_absolute_uri, redirect_round, redirect_tournament, reverse_round, reverse_tournament
from utils.mixins import (AdministratorMixin, AssistantMixin, TabbycatPageTitlesMixin,
                          WarnAboutDatabaseUseMixin, WarnAboutLegacySendgridConfigVarsMixin)
from utils.page_cache import cache_public_page
from utils.tables import TabbycatTableBuilder
from utils.views import ModelFormSetView, PostOnlyRedirectView, VueTableTemplateView

from . import home_designs
from .forms import (RoundWeightForm, ScheduleEventForm,
                    SetCurrentRoundMultipleBreakCategoriesForm,
                    SetCurrentRoundSingleBreakCategoryForm, TournamentConfigureForm,
                    TournamentStartForm)
from .mixins import PublicTournamentPageMixin, RoundMixin, TournamentMixin
from .models import DemoTournamentLog, ScheduleEvent, Tournament

from .utils import get_side_name, personal_organization_for

User = get_user_model()
logger = logging.getLogger(__name__)


def _send_tournament_created_email(user, tournament, tournament_url):
    """Send the HTML welcome email to a newly created tournament owner."""
    owner_email = getattr(user, 'email', None)
    if not owner_email:
        return

    owner_name = (user.get_full_name() or '').strip() or user.username
    context = {
        'owner_name': owner_name,
        'tournament_name': tournament.name,
        'tournament_slug': tournament.slug,
        'tournament_url': tournament_url,
    }

    try:
        message = EmailMultiAlternatives(
            subject=f'Your NekoTab Tournament "{tournament.name}" is Ready!',
            body=render_to_string('emails/tournament_created.txt', context),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[owner_email],
        )
        message.attach_alternative(
            render_to_string('emails/tournament_created.html', context),
            'text/html',
        )
        message.send(fail_silently=True)
        logger.info("Tournament creation owner email sent to '%s' for '%s'",
                    owner_email, tournament.name)
    except Exception as e:
        logger.error("Failed to send tournament creation owner email: %s",
                     e, exc_info=True)


def _premium_gate_on():
    """Whether the access paywall is enforcing right now.

    Read through donations.flags so the analytics dashboard can switch the
    paywall off without a deploy — the templates gate all their pricing copy on
    this, so flipping it is what makes tournament creation stop asking for
    money. Falls back to the setting when `donations` is absent (upstream
    Tabbycat) or the lookup fails.
    """
    try:
        from donations.flags import premium_gate_enabled
        return premium_gate_enabled()
    except ImportError:
        pass
    except Exception:
        logger.exception('Premium flag lookup failed; using the settings default')
    return bool(getattr(settings, 'PREMIUM_ENABLED', False))


class PricingView(TemplateView):
    """Standalone /pricing/ page explaining NekoTab Premium.

    Public and indexable: it is the page people are sent to when they ask
    "wait, NekoTab costs money now?", so it has to answer that without a login.
    """
    template_name = 'pages/pricing.html'

    def get_context_data(self, **kwargs):
        kwargs['price_label'] = getattr(settings, 'PREMIUM_PRICE_LABEL', '$5')
        kwargs['premium_enabled'] = _premium_gate_on()
        kwargs['trial_days'] = getattr(settings, 'PREMIUM_TRIAL_DAYS', 0)
        kwargs['canonical_url'] = '%s/pricing/' % getattr(
            settings, 'SITE_BASE_URL', 'https://nekotab.com').rstrip('/')
        kwargs['pro_price'] = getattr(settings, 'PRO_PRICE_LABEL', '$15')
        kwargs['club_price'] = getattr(settings, 'CLUB_PRICE_LABEL', '$50')
        kwargs['club_extra_price'] = getattr(settings, 'CLUB_EXTRA_PRICE_LABEL', '$5')
        return super().get_context_data(**kwargs)


class PublicSiteIndexView(WarnAboutDatabaseUseMixin, WarnAboutLegacySendgridConfigVarsMixin, TemplateView):
    template_name = 'nekotab_home.html'

    # NOTE: no redirect for authenticated users.
    #
    # This used to bounce anyone logged in straight to /me, on every single
    # visit to `/` — not just after login. The effect was that a signed-in user
    # could never reach the home page at all: not the pricing band, not the
    # motion bank links, not the showcase, not the footer. They had to log out
    # to read their own marketing.
    #
    # Signed-in users now get the home page like everybody else, and reach their
    # dashboard through the Dashboard button in the nav. LOGIN_REDIRECT_URL is
    # already '/', so nothing else had to change for the post-login landing.

    def get_context_data(self, **kwargs):
        # Multi-tenancy: each user sees ONLY their own + shared + listed tournaments
        user = self.request.user
        kwargs['primary_workspace_url'] = None
        # Featured tournaments for the public showcase. Cached and hard-capped
        # inside the helper, so this stays a constant-cost addition to the
        # busiest page on the site however many get featured.
        from .models import get_homepage_stats, get_showcase_tournaments
        kwargs['showcase_tournaments'] = get_showcase_tournaments()
        kwargs['homepage_stats'] = get_homepage_stats()
        kwargs['premium_enabled'] = _premium_gate_on()
        if user.is_authenticated:
            try:
                visible = Tournament.objects.visible_to(user)
                kwargs['my_tournaments_active'] = visible.filter(
                    models.Q(owner=user)
                ).filter(active=True)
                kwargs['my_tournaments_inactive'] = visible.filter(
                    models.Q(owner=user)
                ).filter(active=False)

                # "Shared with me" = visible but not owned by me and not just listed
                from organizations.models import OrganizationMembership
                user_org_ids = list(
                    OrganizationMembership.objects.filter(user=user)
                    .values_list('organization_id', flat=True)
                )
                kwargs['shared_tournaments'] = visible.filter(active=True).exclude(
                    owner=user,
                ).exclude(
                    # Exclude purely-listed tournaments (ones where user has no role)
                    models.Q(is_listed=True)
                    & ~models.Q(owner=user)
                    & ~models.Q(id__in=self._get_permission_ids(user))
                    & ~models.Q(id__in=self._get_membership_ids(user))
                    & ~models.Q(organization_id__in=user_org_ids)
                )

                # Organization context: group user's tournaments by org
                from organizations.models import get_user_organizations
                kwargs['user_organizations'] = get_user_organizations(user).prefetch_related(
                    models.Prefetch(
                        'tournaments',
                        queryset=Tournament.objects.filter(active=True),
                        to_attr='active_tournaments',
                    ),
                )

                # Direct workspace URL for home navbar/actions
                base_domain = (getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '') or '').strip()
                if base_domain:
                    owned_workspace_slug = (
                        OrganizationMembership.objects.filter(
                            user=user,
                            role=OrganizationMembership.Role.OWNER,
                            organization__is_workspace_enabled=True,
                        )
                        .values_list('organization__slug', flat=True)
                        .first()
                    )
                    if not owned_workspace_slug:
                        owned_workspace_slug = (
                            OrganizationMembership.objects.filter(
                                user=user,
                                organization__is_workspace_enabled=True,
                            )
                            .values_list('organization__slug', flat=True)
                            .first()
                        )
                    if owned_workspace_slug:
                        kwargs['primary_workspace_url'] = f"https://{owned_workspace_slug}.{base_domain}/"

                # Superusers can also see unassigned tournaments
                if user.is_superuser:
                    kwargs['unassigned_active'] = Tournament.objects.filter(owner__isnull=True, active=True)
                    kwargs['unassigned_inactive'] = Tournament.objects.filter(owner__isnull=True, active=False)
                else:
                    kwargs['unassigned_active'] = Tournament.objects.none()
                    kwargs['unassigned_inactive'] = Tournament.objects.none()
            except (FieldError, DatabaseError):
                logger.exception("Failed loading authenticated homepage tournament context; falling back to empty sets.")
                kwargs['my_tournaments_active'] = Tournament.objects.none()
                kwargs['my_tournaments_inactive'] = Tournament.objects.none()
                kwargs['shared_tournaments'] = Tournament.objects.none()
                kwargs['unassigned_active'] = Tournament.objects.none()
                kwargs['unassigned_inactive'] = Tournament.objects.none()
                kwargs['user_organizations'] = []
                kwargs['primary_workspace_url'] = None
        else:
            kwargs['my_tournaments_active'] = Tournament.objects.none()
            kwargs['my_tournaments_inactive'] = Tournament.objects.none()
            kwargs['shared_tournaments'] = Tournament.objects.none()
            kwargs['unassigned_active'] = Tournament.objects.none()
            kwargs['unassigned_inactive'] = Tournament.objects.none()
            kwargs['user_organizations'] = []
            kwargs['primary_workspace_url'] = None

        # Listed / public showcase tournaments (always shown if any)
        try:
            kwargs['listed_tournaments'] = Tournament.objects.filter(
                is_listed=True, active=True,
            ).annotate(
                team_count=Count('team', distinct=True),
                round_count=Count('round', distinct=True),
                adj_count=Count('adjudicator', distinct=True),
            ).order_by('-created_at')
        except (FieldError, DatabaseError):
            logger.exception("Failed loading listed tournaments for homepage; using empty queryset.")
            kwargs['listed_tournaments'] = Tournament.objects.none()

        # Site admins get a Hide button on each listed tournament.
        kwargs['can_curate'] = bool(getattr(user, 'is_superuser', False))
        # The featured-event band above the hero. It lives in the private
        # portal app; without it, or with nothing published, nothing renders.
        kwargs['home_feature'] = None
        try:
            from portal.home import home_feature
        except ImportError:
            pass
        else:
            try:
                kwargs['home_feature'] = home_feature(self.request)
            except Exception:
                logger.exception('Featured event lookup failed; rendering the home page without it')

        # Retain legacy keys (filtered) in case other templates/components expect them
        kwargs['tournaments'] = kwargs['my_tournaments_active']
        kwargs['inactive'] = kwargs['my_tournaments_inactive']
        return super().get_context_data(**kwargs)

    @staticmethod
    def _get_permission_ids(user):
        from users.models import UserPermission
        return UserPermission.objects.filter(user=user).values_list(
            'tournament_id', flat=True).distinct()

    @staticmethod
    def _get_membership_ids(user):
        from users.models import Membership
        return Membership.objects.filter(user=user).values_list(
            'group__tournament_id', flat=True).distinct()

class ClaimTournamentOwnershipView(LoginRequiredMixin, PostOnlyRedirectView):
    """Allows a logged-in user to claim ownership of a tournament that has no owner.
    Superusers may override an existing owner if necessary.
    """

    def post(self, request, *args, **kwargs):
        slug = kwargs.get('slug')
        tournament = get_object_or_404(Tournament, slug=slug)

        if tournament.owner is None or request.user.is_superuser:
            tournament.owner = request.user
            tournament.save(update_fields=['owner'])
            messages.success(request, _("You now own '%(t)s'.") % {'t': tournament.name})
        else:
            messages.error(request, _("That tournament is already owned by another user."))

        return redirect('tabbycat-index')


class TournamentPublicHomeView(TournamentMixin, TemplateView):
    """A tournament's public front page, in the design its director chose."""

    template_name = 'public_tournament_index.html'

    def dispatch(self, request, *args, **kwargs):
        chosen = home_designs.design_of(self.tournament)
        asked = request.GET.get('design')
        self.preview = asked in home_designs.DESIGN_IDS or asked == home_designs.STANDARD
        self.design = asked if self.preview else chosen
        self.custom = home_designs.published_custom(self.tournament) if self.design == home_designs.CUSTOM else None
        if self.design == home_designs.CUSTOM and self.custom is None:
            self.design = home_designs.STANDARD
        # The design is part of the cache key, so choosing another one shows at once.
        version = getattr(self.custom, 'pk', '')
        cached = cache_public_page(settings.PUBLIC_FAST_CACHE_TIMEOUT, key_prefix=f'home-{self.design}-{version}')
        return cached(super().dispatch)(request, *args, **kwargs)

    def get_template_names(self):
        return [self.template_name if self.design == home_designs.STANDARD else f'home/{self.design}.html']

    def add_design_context(self, kwargs):
        t = self.tournament
        subdomain = getattr(self.request, 'subdomain_tournament', None)
        kwargs['home'] = home = home_designs.home_context(t, {
            'teams': kwargs['team_count'], 'judges': kwargs['adj_count'], 'motions': kwargs['motion_count'],
        }, on_subdomain=subdomain == t.slug)
        kwargs['design'] = self.design
        kwargs['preview'] = self.preview
        user = self.request.user
        kwargs['greet_name'] = (user.first_name or user.username) if user.is_authenticated else ''
        block = kwargs['content_block']
        event = {
            '@context': 'https://schema.org', '@type': 'Event', 'name': t.name,
            'description': f'{t.name} — debate tournament hosted on NekoTab.',
            'url': self.request.build_absolute_uri('/' if subdomain == t.slug else self.request.path),
            'organizer': {'@type': 'Organization', 'name': (block and block.host_organization) or t.name},
        }
        if block and block.start_date:
            event['startDate'] = block.start_date.isoformat()
        if block and block.end_date:
            event['endDate'] = block.end_date.isoformat()
        if block and block.location:
            event['location'] = {'@type': 'Place', 'name': block.location}
        kwargs['event_jsonld'] = event
        if self.custom is not None:
            kwargs['custom'] = self.custom.render(t, home)
            if kwargs['custom'].get('description'):
                kwargs['meta_description'] = kwargs['custom']['description']
            # A page with enough of its own to read may be indexed before the tournament has results.
            if kwargs['custom'].get('indexable'):
                kwargs['meets_content_threshold'] = True

    def get_context_data(self, **kwargs):
        kwargs['public_index'] = True
        t = self.tournament

        # --- Tournament stats for summary cards ---
        try:
            kwargs['team_count'] = t.team_set.count()
        except Exception:
            kwargs['team_count'] = 0
        try:
            kwargs['round_count'] = t.round_set.count()
            kwargs['completed_round_count'] = t.round_set.filter(completed=True).count()
            # For the SVG ring progress widget
            kwargs['remaining_round_count'] = kwargs['round_count'] - kwargs['completed_round_count']
            if kwargs['round_count'] > 0:
                progress = kwargs['completed_round_count'] / kwargs['round_count']
                kwargs['ring_offset'] = int(157 * (1 - progress))
            else:
                kwargs['ring_offset'] = 157
        except Exception:
            kwargs['round_count'] = 0
            kwargs['completed_round_count'] = 0
            kwargs['remaining_round_count'] = 0
            kwargs['ring_offset'] = 157
        try:
            kwargs['adj_count'] = t.adjudicator_set.count()
        except Exception:
            kwargs['adj_count'] = 0
        try:
            from motions.models import Motion
            kwargs['motion_count'] = Motion.objects.filter(round__tournament=t).count()
        except Exception:
            kwargs['motion_count'] = 0
        try:
            kwargs['speaker_count'] = t.speaker_set.count()
        except Exception:
            kwargs['speaker_count'] = 0

        # --- Content block (editable tournament description) ---
        try:
            from content.models import TournamentContentBlock
            kwargs['content_block'] = TournamentContentBlock.objects.get(tournament=t)
        except Exception:
            kwargs['content_block'] = None

        # --- Content threshold for noindex decision ---
        try:
            from content.templatetags.content_tags import content_threshold_met as _threshold
            kwargs['meets_content_threshold'] = _threshold(t)
        except Exception:
            kwargs['meets_content_threshold'] = False

        kwargs['preview'] = self.preview
        if self.design != home_designs.STANDARD:
            self.add_design_context(kwargs)
        return super().get_context_data(**kwargs)


class SetHomeDesignView(AdministratorMixin, TournamentMixin, PostOnlyRedirectView):
    """Choose the design of the public home page from the admin overview."""

    edit_permission = Permission.EDIT_SETTINGS

    def get_redirect_url(self, *args, **kwargs):
        return reverse_tournament('tournament-admin-home', self.tournament)

    def post(self, request, *args, **kwargs):
        t = self.tournament
        design = request.POST.get('design', '')
        names = {home_designs.STANDARD: _("Standard"), home_designs.CUSTOM: _("Designed with Emet"),
                 **{d[0]: d[1] for d in home_designs.DESIGNS}}
        if design not in names:
            messages.error(request, _("That design doesn't exist. Nothing was changed."))
        elif design == home_designs.CUSTOM and home_designs.published_custom(t) is None:
            messages.error(request, _("There is no published Emet design for this tournament yet."))
        else:
            t.preferences['public_features__home_design'] = design
            messages.success(request, _("Your public home page now uses the %(design)s design.") % {'design': names[design]})
        return super().post(request, *args, **kwargs)


class BaseTournamentDashboardHomeView(TournamentMixin, WarnAboutDatabaseUseMixin, WarnAboutLegacySendgridConfigVarsMixin, TemplateView):

    def get_context_data(self, **kwargs):
        t = self.tournament
        updates = 10  # Number of items to fetch

        try:
            current_round = t.current_round
        except Exception:
            logger.exception("Failed resolving current round for tournament %s", t.slug)
            current_round = None

        kwargs["round"] = current_round
        kwargs["tournament_slug"] = t.slug
        kwargs["readthedocs_version"] = getattr(settings, "READTHEDOCS_VERSION", "")

        try:
            kwargs["blank"] = not (t.team_set.exists() or t.adjudicator_set.exists() or t.venue_set.exists())
            # Fewer than two teams: nothing can run yet, so adding teams comes first.
            kwargs["needs_teams"] = t.team_set.count() < 2 and not t.round_set.filter(debate__isnull=False).exists()
        except Exception:
            logger.exception("Failed computing blank dashboard state for tournament %s", t.slug)
            kwargs["blank"] = kwargs["needs_teams"] = False
        base = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '') or ''
        kwargs["main_site"] = f"https://{base}" if base else ''
        kwargs["has_portal"] = 'portal' in settings.INSTALLED_APPS
        kwargs["home_design"] = home_designs.design_of(t)
        kwargs["home_designs"] = [{'id': i, 'name': name, 'line': line} for i, name, line in home_designs.DESIGNS]
        kwargs["custom_design"] = home_designs.published_custom(t)
        # Open the picker while the tournament is being set up; afterwards it folds to one line.
        kwargs["home_picker_open"] = kwargs["needs_teams"] or (
            kwargs["home_design"] == home_designs.STANDARD and not t.round_set.filter(completed=True).exists())

        try:
            action_perm = has_permission(self.request.user, 'view.actionlogentry', self.tournament)
        except Exception:
            logger.exception("Failed checking action log permission for tournament %s", t.slug)
            action_perm = False

        kwargs["initialActions"] = json.dumps([])
        if action_perm:
            try:
                # Avoid prefetching generic relations so stale content types can't break the dashboard.
                actions = ActionLogEntry.objects.filter(tournament=t).select_related('user').order_by('-timestamp')[:updates]
                serialized_actions = []
                for action in actions:
                    try:
                        serialized_actions.append(action.serialize)
                    except Exception:
                        logger.exception("Failed serializing action log entry %s for tournament %s", action.pk, t.slug)
                kwargs["initialActions"] = json.dumps(serialized_actions)
            except Exception:
                logger.exception("Failed loading action log feed for tournament %s", t.slug)

        try:
            results_perm = has_permission(self.request.user, 'view.ballotsubmission', self.tournament)
        except Exception:
            logger.exception("Failed checking ballot permission for tournament %s", t.slug)
            results_perm = False

        kwargs["initialBallots"] = json.dumps([])
        if results_perm and current_round is not None:
            try:
                debates = current_round.debate_set.filter(
                    ballotsubmission__confirmed=True,
                ).order_by('-ballotsubmission__timestamp')[:updates]
                populate_confirmed_ballots(debates, results=True)
                subs = []
                for debate in debates:
                    ballot = getattr(debate, '_confirmed_ballot', None)
                    if ballot is None:
                        continue
                    try:
                        subs.append(ballot.serialize_like_actionlog)
                    except Exception:
                        logger.exception("Failed serializing confirmed ballot %s for tournament %s", ballot.pk, t.slug)
                kwargs["initialBallots"] = json.dumps(subs)
            except Exception:
                logger.exception("Failed loading confirmed ballot feed for tournament %s", t.slug)

        status = None
        kwargs["total_debates"] = 0
        if current_round is not None:
            try:
                status = current_round.draw_status
                kwargs["total_debates"] = current_round.debate_set.count()
            except Exception:
                logger.exception("Failed loading round summary for tournament %s", t.slug)

        try:
            graph_perm = has_permission(self.request.user, 'view.ballotsubmission.graph', self.tournament)
        except Exception:
            logger.exception("Failed checking graph permission for tournament %s", t.slug)
            graph_perm = False

        kwargs["initial_graph_data"] = json.dumps([])
        if current_round is not None and (status == Round.Status.CONFIRMED or status == Round.Status.RELEASED) and graph_perm:
            try:
                ballots = BallotSubmission.objects.filter(
                    debate__round=current_round, discarded=False).select_related(
                    'submitter', 'debate')
                stats = []
                for ballotsub in ballots:
                    try:
                        stats.append({'ballot': ballotsub.serialize(t)})
                    except Exception:
                        logger.exception("Failed serializing graph ballot %s for tournament %s", ballotsub.pk, t.slug)
                kwargs["initial_graph_data"] = json.dumps(stats)
            except Exception:
                logger.exception("Failed loading graph ballot data for tournament %s", t.slug)

        kwargs["overview_permissions"] = json.dumps({
            "graph": graph_perm,
            "actionlog": action_perm,
            "results": results_perm,
        })

        return super().get_context_data(**kwargs)


class TournamentAssistantHomeView(AssistantMixin, BaseTournamentDashboardHomeView):
    template_name = 'assistant_tournament_index.html'


class TournamentAdminHomeView(AdministratorMixin, BaseTournamentDashboardHomeView):
    template_name = 'tournament_index.html'
    view_permission = True


class CompleteRoundCheckView(AdministratorMixin, RoundMixin, TemplateView):
    template_name = 'round_complete_check.html'
    view_permission = True

    def get_context_data(self, **kwargs):
        prior_rounds_not_completed = self.tournament.round_set.filter(
            Q(break_category=self.round.break_category) | Q(break_category__isnull=True),
            completed=False, seq__lt=self.round.seq,
        )
        kwargs['number_of_prior_rounds_not_completed'] = prior_rounds_not_completed.count()
        kwargs['prior_rounds_not_completed'] = format_html_join(
            ", ",
            "<a href=\"{}\" class=\"alert-link\">{}</a>",
            ((reverse_round('tournament-complete-round-check', r), r.name)
                for r in prior_rounds_not_completed),
        )

        kwargs['num_unconfirmed'] = self.round.debate_set.filter(
            result_status__in=[Debate.STATUS_NONE, Debate.STATUS_DRAFT]).count()
        kwargs['increment_ok'] = kwargs['num_unconfirmed'] == 0
        kwargs['emails_sent'] = BulkNotification.objects.filter(
            tournament=self.tournament, round=self.round, event=BulkNotification.EventType.POINTS).exists()
        return super().get_context_data(**kwargs)


class CompleteRoundToggleSilentView(AdministratorMixin, RoundMixin, PostOnlyRedirectView):
    round_redirect_pattern_name = 'tournament-complete-round-check'
    edit_permission = Permission.SILENCE_ROUND

    def post(self, request, *args, **kwargs):
        self.round.silent = request.POST["state"] != "True"
        self.round.save()

        if self.round.silent:
            messages.success(request, _("%(round)s has been marked as silent.") % {'round': self.round.name})
        else:
            messages.success(request, _("%(round)s has been unmarked as silent.") % {'round': self.round.name})

        return super().post(request, *args, **kwargs)


class CompleteRoundView(RoundMixin, AdministratorMixin, LogActionMixin, PostOnlyRedirectView):

    action_log_type = ActionLogEntry.ActionType.ROUND_COMPLETE
    edit_permission = Permission.CONFIRM_ROUND

    def post(self, request, *args, **kwargs):
        self.round.completed = True
        self.round.save()
        self.log_action(round=self.round, content_object=self.round)

        incomplete_rounds = self.tournament.round_set.filter(completed=False)

        if not incomplete_rounds.exists():
            messages.success(request, _("%(round)s has been marked as completed. "
                "All rounds are now completed, so you're done with the tournament! "
                "Congratulations!") % {'round': self.round.name})
            return redirect_tournament('tournament-admin-home', self.tournament)

        elif not self.round.next:
            messages.success(request, _("%(round)s has been marked as completed. "
                "That's the last round in that sequence! Going back to the first "
                "round that hasn't been marked as completed.") % {'round': self.round.name})
            # guaranteed to exist, otherwise the first 'if' statement would have been false
            round_for_redirect = incomplete_rounds.order_by('seq').first()
            return redirect_round('availability-index', round_for_redirect)

        if (self.round.stage == Round.Stage.PRELIMINARY and
                self.round.next.stage == Round.Stage.ELIMINATION):

            incomplete_prelim_rounds = incomplete_rounds.filter(stage=Round.Stage.PRELIMINARY)

            if not incomplete_prelim_rounds.exists():
                messages.success(request, _("%(round)s has been marked as completed. "
                    "You've made it to the end of the preliminary rounds! Congratulations! "
                    "The next step is to generate the break.") % {'round': self.round.name})
                return redirect_tournament('breakqual-index', self.tournament)

            else:
                messages.success(request, _("%(round)s has been marked as completed. "
                    "That was the last preliminary round, but one or more preliminary "
                    "rounds are still not completed. Going back to the first incomplete "
                    "preliminary round.") % {'round': self.round.name})
                round_for_redirect = incomplete_prelim_rounds.order_by('seq').first()
                return redirect_round('availability-index', round_for_redirect)

        else:
            messages.success(request, _("%(this_round)s has been marked as completed. "
                "Moving on to %(next_round)s! Woohoo! Keep it up!") % {
                'this_round': self.round.name, 'next_round': self.round.next.name,
            })
            return redirect_round('availability-index', self.round.next)


class CreateTournamentView(LoginRequiredMixin, WarnAboutDatabaseUseMixin, CreateView):
    """This view allows any logged-in user to create a new tournament.
    The creator automatically becomes the sole owner."""

    model = Tournament
    form_class = TournamentStartForm
    template_name = "create_tournament.html"
    db_warning_severity = messages.ERROR

    def form_valid(self, form):
        form.instance.owner = self.request.user

        # Auto-assign organization: use the user's existing org, or create a
        # personal one. This was an inline copy of what is now
        # tournaments.utils.personal_organization_for; three creation paths had
        # drifted apart around a NOT NULL field, and the one that never got a
        # copy (the archive importer) crashed on every upload.
        form.instance.organization = personal_organization_for(self.request.user)

        try:
            tournament = form.save()
        except Exception:
            logger.exception("CreateTournamentView failed while saving tournament")
            form.add_error(None, _("We couldn't create your tournament right now. Please try again."))
            return self.form_invalid(form)

        if self.request.user.email:
            tournament.preferences['email__reply_to_address'] = self.request.user.email

        # Grant the creator all permissions on this tournament
        UserPermission.objects.bulk_create([
            UserPermission(user=self.request.user, permission=perm, tournament=tournament)
            for perm in Permission
        ], ignore_conflicts=True)

        # Warm the permission cache for the creator
        if not hasattr(self.request.user, '_permissions'):
            self.request.user._permissions = {}
        self.request.user._permissions[tournament.slug] = set(Permission)

        messages.success(self.request, _("Success! Your tournament has been created."))

        # Build the tournament URL (subdomain-aware)
        tournament_url = build_tournament_absolute_uri(self.request, tournament)

        # Send admin notification email (non-blocking)
        try:
            send_mail(
                subject="[NekoTab] New Tournament Created",
                message=(
                    "A new tournament has been created on NekoTab.\n\n"
                    f"Created by: {self.request.user.username} ({self.request.user.email})\n"
                    f"Tournament Name: {tournament.name}\n"
                    f"Slug: {tournament.slug}\n"
                    f"URL: {tournament_url}\n"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[getattr(settings, 'ADMIN_NOTIFICATION_EMAIL', settings.DEFAULT_FROM_EMAIL)],
                fail_silently=True,
            )
            logger.info("Tournament creation admin email sent for '%s'", tournament.name)
        except Exception as e:
            logger.error("Failed to send tournament creation admin email: %s", e, exc_info=True)

        _send_tournament_created_email(self.request.user, tournament, tournament_url)

        # Warm the subdomain-exists cache so the redirect lands immediately
        from django.core.cache import cache
        cache.set(f'subdom_tour_exists_{tournament.slug.lower()}', True, 300)

        # The home page picked on the form. "custom" is not a setting yet: the standard page
        # shows until a page made with Emet is published.
        design = self.request.POST.get('home_design', '')
        if design in home_designs.DESIGN_IDS:
            tournament.preferences['public_features__home_design'] = design

        preset_slug = (self.request.POST.get('preset') or '').strip().lower()
        if preset_slug:
            try:
                from options.presets import get_preset_from_slug
                get_preset_from_slug(preset_slug)
            except ValueError:
                preset_slug = ''

        if preset_slug:
            configure_url = reverse_tournament('tournament-configure', tournament=tournament)
            next_url = f"{configure_url}?preset={preset_slug}"
        else:
            next_url = reverse_tournament('tournament-configure', tournament=tournament)

        if design == home_designs.CUSTOM:
            studio_url = home_designs.studio_entry(self.request.user, tournament)
            if studio_url:
                return redirect(studio_url)

        # Send an unpaid tournament to the purchase page rather than letting
        # the paywall middleware bounce it there. Same destination, but the
        # director arrives at a page that explains the charge instead of
        # getting redirected out of a workspace they just watched load.
        premium_url = self._premium_redirect_url(tournament, next_url)
        if premium_url:
            return redirect(premium_url)

        return redirect(next_url)

    @staticmethod
    def _premium_redirect_url(tournament, next_url):
        """Purchase-page URL if this tournament needs paying for, else ''."""
        try:
            from donations.premium import premium_page_url, tournament_is_premium
        except ImportError:
            return ''  # `donations` is NekoTab-only; upstream Tabbycat runs without it.
        try:
            if tournament_is_premium(tournament):
                return ''
            from urllib.parse import quote
            return '%s?next=%s' % (premium_page_url(tournament.pk), quote(next_url, safe=''))
        except Exception:
            logger.exception("Premium check failed after tournament creation; "
                             "sending the director to their tournament as normal")
            return ''

    def get_context_data(self, **kwargs):
        demo_datasets = [
            ('minimal8team', _("8-team generic dataset")),
            ('australs24team', _("24-team Australs dataset")),
            ('bp88team', _("88-team BP dataset")),
        ]
        kwargs['demo_datasets'] = demo_datasets
        demo_slugs = [slug for slug, _ in demo_datasets]
        kwargs['preexisting'] = Tournament.objects.filter(slug__in=demo_slugs).values_list('slug', flat=True)

        kwargs['premium_enabled'] = _premium_gate_on()
        kwargs['price_label'] = getattr(settings, 'PREMIUM_PRICE_LABEL', '$5')
        kwargs['trial_days'] = getattr(settings, 'PREMIUM_TRIAL_DAYS', 0)
        kwargs['demo_enabled'] = getattr(settings, 'DEMO_TOURNAMENT_ENABLED', True)
        kwargs['demo_lifetime_hours'] = getattr(settings, 'DEMO_TOURNAMENT_LIFETIME_HOURS', 3)
        # Shown on the button so somebody who has spent their allowance learns
        # it before clicking, rather than from an error afterwards.
        demo_limit = int(getattr(settings, 'DEMO_TOURNAMENT_LIFETIME_LIMIT', 3) or 0)
        used = DemoTournamentLog.lifetime_count(self.request.user) if demo_limit else 0
        kwargs['demo_limit'] = demo_limit
        kwargs['demo_used'] = used
        kwargs['demo_remaining'] = max(0, demo_limit - used) if demo_limit else None
        kwargs['demo_exhausted'] = bool(demo_limit and used >= demo_limit)

        kwargs['home_designs'] = [{'id': d[0], 'name': d[1], 'line': d[2]} for d in home_designs.DESIGNS]
        kwargs['has_studio'] = home_designs.studio_available()
        chosen = self.request.POST.get('home_design') or self.request.GET.get('design') or ''
        kwargs['home_design'] = chosen if chosen in home_designs.DESIGN_IDS or (
            chosen == home_designs.CUSTOM and kwargs['has_studio']) else home_designs.STANDARD
        kwargs['pro_price'] = getattr(settings, 'PRO_PRICE_LABEL', '$15')

        preset_slug = (self.request.GET.get('preset') or '').strip().lower()
        kwargs['preset_slug'] = ''
        kwargs['preset_name'] = ''
        if preset_slug:
            try:
                from options.presets import get_preset_from_slug
                kwargs['preset_name'] = str(get_preset_from_slug(preset_slug).name)
                kwargs['preset_slug'] = preset_slug
            except ValueError:
                pass

        return super().get_context_data(**kwargs)

    def get_success_url(self):
        return reverse_lazy('tournament-create')



class CreateDemoTournamentView(LoginRequiredMixin, View):
    """Spin up a throwaway tournament that deletes itself in a few hours.

    POST only. A GET that creates a tournament would be fired by link
    prefetchers, crawlers and every "open in new tab" — the browser is entitled
    to assume GET is safe, and this is emphatically not.

    Login is required because a Tournament needs an owner and a non-null
    organization, because an anonymous creation endpoint is a free-for-all, and
    because a lifetime allowance is meaningless without an account to charge it
    to.

    Demos are never paywalled and never counted in any metric, but each account
    only ever gets DEMO_TOURNAMENT_LIFETIME_LIMIT of them. The allowance is
    counted from DemoTournamentLog rows, which outlive the tournaments — see
    that model for why.
    """
    http_method_names = ['post']

    #: Give up rather than loop forever if the random space is somehow exhausted.
    MAX_SLUG_ATTEMPTS = 10

    def post(self, request, *args, **kwargs):
        if not getattr(settings, 'DEMO_TOURNAMENT_ENABLED', True):
            messages.error(request, _("Demo tournaments are currently disabled."))
            return redirect('tournament-create')

        cap_error = self._cap_error(request.user)
        if cap_error:
            messages.warning(request, cap_error)
            return redirect('tournament-create')

        slug = self._unique_slug()
        if slug is None:
            logger.error("Could not find a free demo slug after %d attempts",
                         self.MAX_SLUG_ATTEMPTS)
            messages.error(request, _("We couldn't start a demo right now. "
                                      "Please try again in a moment."))
            return redirect('tournament-create')

        organization = personal_organization_for(request.user)
        lifetime = int(getattr(settings, 'DEMO_TOURNAMENT_LIFETIME_HOURS', 3))

        form = TournamentStartForm(data={
            'name': getattr(settings, 'DEMO_TOURNAMENT_NAME', 'Demo Tournament'),
            'short_name': _("Demo"),
            'slug': slug,
            'num_prelim_rounds': getattr(settings, 'DEMO_TOURNAMENT_PRELIM_ROUNDS', 3),
            'break_size': getattr(settings, 'DEMO_TOURNAMENT_BREAK_SIZE', 4),
            # Date and venue are required on the form now. A demo has no real
            # ones, so fill them in rather than making the user supply details
            # for a tournament that deletes itself this afternoon. Demos never
            # reach the public list, so these values are never shown to anyone.
            'event_start_date': timezone.localdate(),
            'venue': _("Demo"),
        })
        if not form.is_valid():
            # Nothing here comes from the user, so an invalid form means the
            # generated slug collided with a validator or the form changed
            # under us — either way it is our bug, not theirs.
            logger.error("Demo tournament form rejected generated data: %s", form.errors)
            messages.error(request, _("We couldn't start a demo right now. "
                                      "Please try again in a moment."))
            return redirect('tournament-create')

        form.instance.owner = request.user
        form.instance.organization = organization
        form.instance.is_demo = True
        form.instance.expires_at = timezone.now() + timedelta(hours=lifetime)
        # A demo is never free-forever in the grandfathered sense.
        #
        # `is_listed` is deliberately NOT written here — it belongs to the
        # visibility feature, and its model default is already False. Every
        # query that could expose a demo publicly (`showcase()`, `public()`,
        # anonymous `visible_to()`) filters on `is_demo=False` directly, so the
        # exclusion does not depend on this flag at all.
        form.instance.grandfathered = False

        try:
            # One transaction for the whole thing. TournamentStartForm.save()
            # creates rounds, break categories and feedback questions after
            # inserting the tournament; if any of those fail without a
            # transaction, the tournament row survives as debris — no rounds,
            # so every page redirects away with a warning, and nothing ever
            # cleans it up because it is not expired yet.
            with transaction.atomic():
                # Serialise this user's demo creation before re-counting.
                # Without the lock, two simultaneous POSTs both read a count
                # below the cap and both insert — the check is only meaningful
                # if concurrent attempts queue behind each other.
                self._lock_user(request.user)

                cap_error = self._cap_error(request.user)
                if cap_error:
                    messages.warning(request, cap_error)
                    return redirect('tournament-create')

                tournament = form.save()

                # Same transaction as the tournament, deliberately. If creation
                # rolls back, the allowance must roll back with it — charging
                # somebody a lifetime demo for a tournament they never got is
                # not a mistake that can be undone from their side.
                DemoTournamentLog.objects.create(
                    user=request.user, tournament=tournament, slug=tournament.slug)

                UserPermission.objects.bulk_create([
                    UserPermission(user=request.user, permission=perm, tournament=tournament)
                    for perm in Permission
                ], ignore_conflicts=True)
        except Exception:
            logger.exception("CreateDemoTournamentView failed while saving")
            messages.error(request, _("We couldn't start a demo right now. "
                                      "Please try again in a moment."))
            return redirect('tournament-create')

        # Cache warming only — deliberately outside the transaction.
        if not hasattr(request.user, '_permissions'):
            request.user._permissions = {}
        request.user._permissions[tournament.slug] = set(Permission)

        from django.core.cache import cache
        cache.set(f'subdom_tour_exists_{tournament.slug.lower()}', True, 300)

        messages.success(request, _(
            "Your demo tournament is ready. It will be deleted automatically "
            "in %(hours)d hours — create a real tournament when you're ready "
            "to keep one.") % {'hours': lifetime})

        logger.info("Demo tournament %s created by %s, expires %s",
                    tournament.slug, request.user, tournament.expires_at)

        # No premium redirect: demos bypass the paywall entirely.
        return redirect(reverse_tournament('tournament-configure', tournament=tournament))

    @staticmethod
    def _cap_error(user):
        """Return a message if *user* has spent their lifetime allowance, else ''.

        Checked twice: once before doing any work, for a cheap rejection, and
        again inside the transaction under a lock, which is the authoritative
        one. The first check is an optimisation; deleting it would not change
        what is enforced.
        """
        limit = int(getattr(settings, 'DEMO_TOURNAMENT_LIFETIME_LIMIT', 3) or 0)
        if limit <= 0:
            return ''

        used = DemoTournamentLog.lifetime_count(user)
        if used < limit:
            return ''

        # No "try again later": this allowance does not refill, so saying when
        # the current demos expire would be actively misleading. Point at the
        # two things that actually help instead.
        return _("You've used all %(limit)d of your demo tournaments. The demo "
                 "allowance is once per account and doesn't reset. You can "
                 "create a real tournament any time — or get in touch if you "
                 "need another demo for a good reason.") % {'limit': limit}

    @staticmethod
    def _lock_user(user):
        """Take a row lock on *user* so demo creation serialises per account.

        Feature-gated because SQLite has no SELECT ... FOR UPDATE and Django
        raises NotSupportedError rather than ignoring it. Production is
        Postgres, where the lock is real; on SQLite the surrounding
        transaction is serialised at the database level anyway.
        """
        from django.db import connection

        users = get_user_model().objects.filter(pk=user.pk)
        if connection.features.has_select_for_update:
            users = users.select_for_update()
        list(users)  # force evaluation — the lock is taken on execution

    def _unique_slug(self):
        """Return an unused ``demo-xxxxxxxx`` slug, or None if we can't find one.

        Random rather than sequential so demo URLs are not guessable and
        cannot be enumerated — a demo is scratch space, but it is still
        somebody's scratch space.
        """
        import secrets
        import string

        prefix = getattr(settings, 'DEMO_TOURNAMENT_SLUG_PREFIX', 'demo')
        alphabet = string.ascii_lowercase + string.digits
        for _attempt in range(self.MAX_SLUG_ATTEMPTS):
            candidate = '%s-%s' % (prefix, ''.join(secrets.choice(alphabet) for _ in range(8)))
            if not Tournament.objects.filter(slug__iexact=candidate).exists():
                return candidate
        return None


class RegisterTournamentForm(BaseModelForm):
    """Simplified tournament creation form for the registration flow.
    Unlike TournamentStartForm, this doesn't create break categories,
    permission groups, or feedback questions — those are set up when
    the organizer configures the tournament later."""

    class Meta:
        model = Tournament
        fields = ('name', 'short_name', 'slug')

    num_prelim_rounds = IntegerField(
        min_value=1, max_value=50, initial=5,
        label=_("Number of preliminary rounds"))

    def clean_slug(self):
        from .models import normalize_slug
        raw = self.cleaned_data.get('slug', '')
        normalised = normalize_slug(raw)
        if normalised != raw:
            self.cleaned_data['slug'] = normalised
        return normalised


class RegisterTournamentView(LoginRequiredMixin, CreateView):
    """Streamlined registration flow for single-tournament creation.
    Auto-creates a backend-only Organization with is_workspace_enabled=False."""

    model = Tournament
    form_class = RegisterTournamentForm
    template_name = 'registration/register_tournament.html'

    def form_valid(self, form):
        from django.db import transaction
        from organizations.models import Organization, OrganizationMembership
        from .utils import auto_make_rounds

        try:
            with transaction.atomic():
                org = Organization.objects.create(
                    name=form.cleaned_data['name'],
                    slug=form.cleaned_data['slug'],
                    is_workspace_enabled=False,
                )
                OrganizationMembership.objects.create(
                    organization=org,
                    user=self.request.user,
                    role=OrganizationMembership.Role.OWNER,
                )
                tournament = form.save(commit=False)
                tournament.organization = org
                tournament.owner = self.request.user
                tournament.save()
                if self.request.user.email:
                    tournament.preferences['email__reply_to_address'] = self.request.user.email
                auto_make_rounds(tournament, form.cleaned_data['num_prelim_rounds'])
                tournament.current_round = tournament.round_set.order_by('seq').first()
                tournament.save()
        except Exception:
            logger.exception("RegisterTournamentView failed while creating organization/tournament")
            form.add_error(None, _("We couldn't complete your registration right now. Please try again."))
            return self.form_invalid(form)

        base = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', 'nekotab.com')
        if getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False) and base and is_slug_dns_safe(tournament.slug):
            return redirect(f"https://{tournament.slug.lower()}.{base}/admin/")
        return redirect(f"/{tournament.slug}/admin/")


class TournamentDeleteConfirmView(LoginRequiredMixin, TemplateView):
    """Confirmation + deletion for a tab director removing their own tournament.

    GET is side-effect-free (renders a warning + confirm button) so that email
    link-scanners (Outlook Safe Links, corporate spam filters that pre-fetch
    every URL in an email) can't trigger a real deletion just by visiting the
    link from the payment-reminder email. Only the POST actually deletes.
    """
    template_name = 'delete_tournament_confirm.html'

    def dispatch(self, request, *args, **kwargs):
        self.tournament = get_object_or_404(Tournament, pk=self.kwargs['pk'])
        if not (request.user.is_superuser or self.tournament.owner_id == request.user.id):
            messages.error(request, _("You don't have permission to delete this tournament."))
            return redirect('user-dashboard')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['tournament'] = self.tournament
        return ctx

    def post(self, request, *args, **kwargs):
        from retention.engine import _clear_caches, _clear_protect_refs

        name = self.tournament.name
        try:
            with transaction.atomic():
                _clear_protect_refs(self.tournament)
                _clear_caches(self.tournament)
                self.tournament.delete()
        except Exception:
            logger.exception("Failed to delete tournament #%s via owner request", self.tournament.pk)
            messages.error(request, _("We couldn't delete that tournament. Please contact support."))
            return redirect('user-dashboard')

        messages.success(request, _('"%(name)s" has been deleted.') % {'name': name})
        return redirect('user-dashboard')


class ConfigureTournamentView(AdministratorMixin, TournamentMixin, UpdateView):
    model = Tournament
    form_class = TournamentConfigureForm
    template_name = "configure_tournament.html"
    slug_url_kwarg = 'tournament_slug'
    edit_permission = Permission.EDIT_SETTINGS

    def get_initial(self):
        initial = super().get_initial()
        preset_slug = (self.request.GET.get('preset') or '').strip().lower()
        if preset_slug and self.request.method == 'GET':
            try:
                from options.presets import get_preset_from_slug
                preset_name = str(get_preset_from_slug(preset_slug).name)
                initial['preset_rules'] = preset_name
                messages.info(
                    self.request,
                    _("Preset \"%(preset)s\" has been preselected. Review and save to apply it.") % {
                        'preset': preset_name,
                    },
                )
            except ValueError:
                pass
        return initial

    def get_success_url(self):
        t = self.tournament
        return reverse_tournament('tournament-admin-home', tournament=t)


class SetCurrentRoundView(AdministratorMixin, TournamentMixin, FormView):
    template_name = 'set_current_round.html'
    slug_url_kwarg = 'tournament_slug'
    redirect_field_name = 'next'
    page_title = _('Set Current Round')
    page_emoji = '🙏'

    view_permission = True
    edit_permission = Permission.CONFIRM_ROUND

    def get_form_class(self):
        if self.tournament.breakcategory_set.count() <= 1:
            return SetCurrentRoundSingleBreakCategoryForm
        else:
            return SetCurrentRoundMultipleBreakCategoriesForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['tournament'] = self.tournament
        return kwargs

    def get_redirect_to(self, use_default=True):
        redirect_to = self.request.POST.get(
            self.redirect_field_name,
            self.request.GET.get(self.redirect_field_name, ''),
        )
        if not redirect_to and use_default:
            return reverse_tournament('tournament-admin-home', tournament=self.tournament)
        else:
            return redirect_to

    def form_valid(self, form):
        form.save()
        return super().form_valid(form)

    def get_success_url(self):
        from django.utils.http import url_has_allowed_host_and_scheme
        # Copied from django.contrib.auth.views.LoginView.get_success_url
        redirect_to = self.get_redirect_to(use_default=True)
        url_is_safe = url_has_allowed_host_and_scheme(
            url=redirect_to,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        )
        if not url_is_safe:
            return resolve_url(settings.LOGIN_REDIRECT_URL)
        return redirect_to

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            self.redirect_field_name: self.get_redirect_to(use_default=False),
        })
        return context


class SetRoundWeightingsView(AdministratorMixin, TournamentMixin, FormView):
    template_name = 'set_round_weights.html'
    form_class = RoundWeightForm
    view_permission = True
    edit_permission = Permission.EDIT_ROUND

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['tournament'] = self.tournament
        return kwargs

    def form_valid(self, form):
        form.save()
        messages.success(self.request, _("Successfully set round weights for tapered scoring."))
        return super().form_valid(form)

    def get_success_url(self):
        return reverse_tournament('options-tournament-index', self.tournament)


class FixDebateTeamsView(AdministratorMixin, TournamentMixin, TemplateView):
    template_name = "fix_debate_teams.html"

    def get_incomplete_debates(self):
        # Sides are integers (DebateSide), which can't be keyword names, so
        # annotate as "side_<n>".
        annotations = {  # annotates with the number of DebateTeams on each side in the debate
            'side_%d' % side: Count('debateteam', filter=Q(debateteam__side=side), distinct=True)
            for side in self.tournament.sides
        }
        debates = Debate.objects.filter(round__tournament=self.tournament)
        debates = debates.prefetch_related('debateteam_set__team').annotate(**annotations)

        # A debate is incomplete if there isn't exactly one team on each side
        incomplete_debates = debates.filter(~Q(**{'side_%d' % side: 1 for side in self.tournament.sides}))

        # Finally, go through and populate lists of teams on each side
        for debate in incomplete_debates:
            debate.teams_on_each_side = OrderedDict((side, []) for side in self.tournament.sides)
            for dt in debate.debateteam_set.all():
                try:
                    debate.teams_on_each_side[dt.side].append(dt.team)
                except KeyError:
                    pass

        return incomplete_debates

    def get_context_data(self, **kwargs):
        kwargs['side_names'] = [get_side_name(self.tournament, side, 'full') for side in self.tournament.sides]
        kwargs['incomplete_debates'] = self.get_incomplete_debates()
        return super().get_context_data(**kwargs)

    def dispatch(self, request, *args, **kwargs):
        # Bypass the TournamentMixin checks, to avoid potential redirect loops,
        # but not the permission check, which skipping dispatch() also skipped.
        if not self.test_func():
            return self.handle_no_permission()
        return TemplateView.dispatch(self, request, *args, **kwargs)


class StyleGuideView(TemplateView, TabbycatPageTitlesMixin):
    template_name = 'admin/style_guide.html'
    page_subtitle = 'Contextual sub title'


class SetTournamentScheduleView(AdministratorMixin, TournamentMixin, ModelFormSetView):
    template_name = 'tournament_schedule_edit.html'
    formset_model = ScheduleEvent
    form_class = ScheduleEventForm

    edit_permission = Permission.EDIT_EVENTS
    view_permission = Permission.VIEW_EVENTS

    same_view = 'tournament-set-schedule'

    def get_formset_factory_kwargs(self):
        can_edit = has_permission(self.request.user, self.get_edit_permission(), self.tournament)
        kwargs = super().get_formset_factory_kwargs()
        kwargs.update({
            'form': self.form_class,
            'extra': 3 * int(can_edit),
            'can_delete': can_edit,
        })
        return kwargs

    def get_formset_kwargs(self):
        kwargs = super().get_formset_kwargs()
        kwargs.update({
            'form_kwargs': {'tournament': self.tournament},
        })
        return kwargs

    def get_formset(self):
        formset = super().get_formset()
        if not has_permission(self.request.user, self.get_edit_permission(), self.tournament):
            for form in formset:
                for field in form.fields.values():
                    field.disabled = True
        return formset

    def get_formset_queryset(self):
        return self.tournament.scheduleevent_set.all()

    def formset_valid(self, formset):
        instances = formset.save(commit=False)
        for ev in instances:
            ev.tournament = self.tournament
            ev.save()

        deleted = formset.deleted_objects
        for ev in deleted:
            ev.delete()

        nsaved = len(instances)
        ndeleted = len(deleted)
        messages.success(
            self.request,
            f"Saved {nsaved} event(s), deleted {ndeleted}.",
        )

        if "add_more" in self.request.POST:
            return redirect_tournament(self.same_view, self.tournament)

        return super().formset_valid(formset)

    def get_success_url(self):
        return reverse_tournament('tournament-set-schedule', self.tournament)


class PublicScheduleView(PublicTournamentPageMixin, VueTableTemplateView):
    template_name = 'public_tournament_schedule.html'
    cache_timeout = settings.PUBLIC_SLOW_CACHE_TIMEOUT
    public_page_preference = 'public_schedule'
    page_title = _("Tournament Schedule")
    page_emoji = '⏳'
    cache_timeout = settings.PUBLIC_SLOW_CACHE_TIMEOUT

    def get_table(self):
        events = self.tournament.scheduleevent_set.all()
        table = TabbycatTableBuilder(view=self, sort_key='start_time')
        table.add_schedule_event_columns(events)
        return table

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['schedule_timezone_label'] = get_current_timezone_name()
        return context
