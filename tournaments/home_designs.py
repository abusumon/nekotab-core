"""The designs a director can choose for a tournament's public home page.

``standard`` is the page every tournament starts with. The five others are separate
templates in ``templates/home/``, free for everyone. ``custom`` is a page made with Emet
(NekoTab Pro and Club); it comes from the private ``portal`` app, and the tournament
falls back to the standard page if there is nothing published there.

Every design draws on :func:`home_context`, so what the public may see is decided here
once, from the same settings as the rest of the public site.
"""
import logging
import re

from django.utils.translation import gettext as _

from utils.misc import reverse_round, reverse_tournament

logger = logging.getLogger(__name__)

STANDARD, CUSTOM = 'standard', 'custom'

#: id, name, one line about it
DESIGNS = [
    ('editorial', "Editorial", "Warm paper, big serif headline, orange accents"),
    ('horizon', "Horizon", "Calm lavender with a side bar and a mountain view"),
    ('arena', "Arena", "Dark scoreboard with a live round tracker"),
    ('swiss', "Swiss", "Bold black-and-white grid with one red accent"),
    ('chamber', "Chamber", "Parliament green and brass, centred and formal"),
]
DESIGN_IDS = [d[0] for d in DESIGNS]


def design_of(tournament):
    try:
        value = tournament.pref('home_design')
    except Exception:
        return STANDARD
    return value if value in DESIGN_IDS or value == CUSTOM else STANDARD


def indexable_home_slugs():
    """Tournaments whose own home page is worth indexing before they have results."""
    try:
        from portal.designs import EVENT_PAGES
    except ImportError:
        return []
    from options.models import TournamentPreferenceModel
    return list(TournamentPreferenceModel.objects.filter(
        section='public_features', name='home_design', raw_value=CUSTOM, instance__slug__in=EVENT_PAGES, instance__active=True,
    ).values_list('instance__slug', flat=True))


def published_custom(tournament):
    """The published "Design with Emet" page (an object with ``pk`` and ``render``), or None."""
    try:
        from portal.designs import published_design
    except ImportError:
        return None
    try:
        return published_design(tournament)
    except Exception:
        logger.exception("Custom home page failed for %s", tournament.slug)
        return None


def studio_available():
    """Whether "Design with Emet" exists on this site (it lives in the private ``portal`` app)."""
    from django.apps import apps
    return apps.is_installed('portal')


def studio_entry(user, tournament):
    """Where someone who chose "Design with Emet" goes: the studio, or first the upgrade page
    (which opens the studio once the tournament is on Pro or Club). '' without the studio."""
    if not studio_available():
        return ''
    from urllib.parse import urlencode
    studio = '/portal/design/%s/' % tournament.slug
    try:
        from agent_api.chat import emet_level
        if emet_level(user, tournament) != 'none':
            return studio
    except Exception:
        logger.exception("Could not check Emet access for %s", tournament.slug)
        return studio  # the studio explains itself to anyone who can't use it
    return '/premium/%d/?%s' % (tournament.pk, urlencode({'need': 'design', 'next': studio}))


# ── Title ────────────────────────────────────────────────────────────────────

_TAIL = re.compile(
    r'^(?P<main>.{4,}?)[\s,:–—-]+(?P<tail>(?:(?:edition|season|series|volume|vol\.?|part|chapter|leg|round)\s+\S+)'
    r'|(?:\S*\d\S*(?:\s+(?:edition|season|series))?)|(?:[IVX]{1,5}))$', re.I)


#: Scripts with marks above and below the line, such as Bangla, need more room between lines.
_NOT_LATIN = re.compile(r'[\u0590-\u1dff\u3040-\uffff]')


def split_title(name):
    """'Debate League Edition 1' -> ('Debate League', 'Edition 1'). The second part may be empty."""
    name = ' '.join((name or '').split())
    m = _TAIL.match(name)
    return (m.group('main'), m.group('tail')) if m else (name, '')


def title_size(text):
    """'l', 'm', 's' or 'xs': how large a headline can be set without breaking words or the page."""
    longest = max((len(w) for w in text.split()), default=0)
    n = len(text)
    if longest > 15 or n > 70:
        return 'xs'
    if longest > 11 or n > 40:
        return 's'
    return 'm' if longest > 8 or n > 22 else 'l'


# ── Links ────────────────────────────────────────────────────────────────────

class _Prefs:
    """Tournament settings with a default for any that can't be read."""

    def __init__(self, t):
        self.t = t

    def get(self, name, default=None):
        try:
            return self.t.pref(name)
        except Exception:
            return default


def home_links(t, pref, on_subdomain=False):
    """Every public page that is switched on: [{key, label, url, icon, group, main}]."""
    links = []
    prefix = f'/{t.slug}/'

    def add(key, label, url, icon, group, main=False):
        if on_subdomain and url.startswith(prefix):
            url = '/' + url[len(prefix):]
        links.append({'key': key, 'label': label, 'url': url, 'icon': icon, 'group': group, 'main': main})

    def tourl(name, **kw):
        return reverse_tournament(name, t, kwargs=kw or {})

    def on(name):
        return bool(pref.get(name))

    def off(name):
        return pref.get(name, 'off') in (None, '', 'off')

    if not off('public_draw'):
        if pref.get('public_draw') == 'current':
            if not on('team_tab_released') and t.public_draws_available:
                add('draw', _("Draw"), tourl('draw-public-current-rounds'), 'draw', 'live', True)
        else:
            rounds = [r for r in t.round_set.order_by('seq') if r.draw_status == r.Status.RELEASED]
            for r in reversed(rounds):
                add('draw' if r == rounds[-1] else f'draw-{r.seq}', _("%(round)s draw") % {'round': r.name},
                    reverse_round('draw-public-for-round', r), 'draw', 'live', r == rounds[-1])
    try:  # an optional private add-on
        from arena.context_processors import lobby_url
    except ImportError:
        pass
    else:
        if lobby_url(t):
            add('server', _("Online venues"), lobby_url(t), 'globe', 'live', True)
    if on('public_results') and t.rounds_with_released_results.exists():
        add('results', _("Results"), tourl('results-public-index'), 'results', 'live', True)
    if on('public_motions'):
        add('motions', _("Motions"), tourl('motions-public'), 'motions', 'live', True)
    if on('public_team_standings') and not on('team_tab_released') and t.current_round and t.current_round.prev:
        add('standings', _("Team standings"), tourl('standings-public-teams-current'), 'tab', 'live', True)

    if on('team_tab_released'):
        add('team-tab', _("Team tab"), tourl('standings-public-tab-team'), 'tab', 'tab', True)
    if on('speaker_tab_released'):
        add('speaker-tab', _("Speaker tab"), tourl('standings-public-tab-speaker'), 'speaker', 'tab', True)
    if on('break_category_tabs_released'):
        for c in t.break_categories_nongeneral():
            add(f'bc-{c.slug}', _("%(category)s team tab") % {'category': c.name},
                tourl('standings-public-tab-break-category', category=c.slug), 'tab', 'tab')
    if on('speaker_category_tabs_released'):
        for c in t.speakercategory_set.filter(public=True):
            add(f'sc-{c.slug}', _("%(category)s speaker tab") % {'category': c.name},
                tourl('standings-public-tab-speaker-category', category=c.slug), 'speaker', 'tab')
    if on('replies_tab_released'):
        add('replies-tab', _("Replies tab"), tourl('standings-public-tab-replies'), 'speaker', 'tab')
    if on('adjudicators_tab_released'):
        add('adj-tab', _("Adjudicator tab"), tourl('standings-public-adjudicators-tab'), 'judge', 'tab')
    if on('motion_tab_released'):
        add('motion-tab', _("Motions tab"), tourl('motions-public-statistics'), 'motions', 'tab')
    if on('public_breaking_teams'):
        for c in t.breakcategory_set.all():
            add(f'break-{c.slug}', _("%(category)s break") % {'category': c.name},
                tourl('breakqual-public-teams', category=c.slug), 'trophy', 'tab', True)
    if on('public_breaking_adjs'):
        add('break-adjs', _("Breaking adjudicators"), tourl('breakqual-public-adjs'), 'judge', 'tab')

    if on('public_participants'):
        add('participants', _("Participants"), tourl('participants-public-list'), 'people', 'info', True)
    if on('public_institutions_list'):
        add('institutions', _("Institutions"), tourl('participants-public-institutions-list'), 'building', 'info')
    if on('public_schedule'):
        add('schedule', _("Schedule"), tourl('tournament-public-schedule'), 'calendar', 'info', True)
    if on('public_checkins'):
        add('checkins', _("Check-ins"), tourl('checkins-public-status'), 'check', 'info', True)
    if on('public_diversity'):
        add('diversity', _("Diversity"), tourl('standings-public-diversity'), 'globe', 'info')
    if on('public_side_allocations'):
        add('sides', _("Sides"), tourl('draw-public-side-allocations'), 'draw', 'info')
    if on('feedback_progress'):
        add('feedback-progress', _("Feedback progress"), tourl('public_feedback_progress'), 'check', 'info')

    if pref.get('participant_ballots') == 'public':
        for r in t.current_rounds:
            add(f'ballot-{r.seq}', _("Enter ballot, %(round)s") % {'round': r.name},
                reverse_round('results-public-ballot-submission-index', r), 'pen', 'act')
    if pref.get('participant_feedback') == 'public':
        add('feedback', _("Enter feedback"), tourl('adjfeedback-public-add-index'), 'pen', 'act')
    if on('institution_registration'):
        add('reg-institution', _("Register an institution"), tourl('reg-create-institution'), 'building', 'act', True)
    if on('open_team_registration'):
        add('reg-team', _("Register a team"), tourl('reg-create-team'), 'people', 'act', True)
    if on('open_adj_registration'):
        add('reg-adj', _("Register as an adjudicator"), tourl('reg-create-adjudicator'), 'judge', 'act')

    # One-letter shortcuts: the first free letter of each label.
    used = set()
    for link in links:
        link['shortcut'] = next((ch for ch in link['label'].upper() if 'A' <= ch <= 'Z' and ch not in used), '')
        used.add(link['shortcut'])
    return links


GROUPS = [('live', "Live"), ('tab', "Tabs and breaks"), ('info', "Information"), ('act', "Take part")]


def next_up(t, pref, links, rounds):
    """What a visitor most likely came for: {title, note, url}."""
    by_key = {link['key']: link for link in links}
    for key in ('team-tab', 'speaker-tab'):
        if key in by_key:
            return {'title': by_key[key]['label'], 'note': _("The final tab is out"), 'url': by_key[key]['url']}
    if rounds and all(r['done'] for r in rounds):
        link = by_key.get('results')
        return {'title': _("All rounds completed"), 'note': _("Results are in") if link else _("The tab has not been released yet"),
                'url': link['url'] if link else ''}
    current = next((r for r in rounds if r['current']), None)
    if current is None:
        return {'title': _("Round 1"), 'note': _("Not set up yet"), 'url': ''}
    if 'draw' in by_key:
        return {'title': _("%(round)s draw") % {'round': current['name']}, 'note': _("Released, see your room"),
                'url': by_key['draw']['url']}
    return {'title': _("%(round)s draw") % {'round': current['name']}, 'note': _("Yet to be released"), 'url': ''}


def home_context(t, counts, on_subdomain=False):
    """Everything the designs show. ``counts``: teams, judges, speakers, motions."""
    pref = _Prefs(t)
    current = t.current_round
    rounds = [{'name': r.name, 'abbr': r.abbreviation, 'done': r.completed, 'current': current is not None and r.pk == current.pk
               and not r.completed, 'elim': r.is_break_round} for r in t.round_set.order_by('seq')]
    done = sum(r['done'] for r in rounds)
    links = home_links(t, pref, on_subdomain)
    main, accent = split_title(t.name)
    total = len(rounds)
    seats = []
    if rounds:
        # Chamber: one seat per round on a half circle, from left to right.
        import math
        for i, r in enumerate(rounds):
            angle = math.pi * (1 - (i + .5) / total)
            seats.append(dict(r, x=round(200 + 168 * math.cos(angle), 1), y=round(196 - 168 * math.sin(angle), 1)))
    stats = [
        {'key': 'people', 'icon': 'people', 'n': counts['teams'], 'label': _("Teams")},
        {'key': 'judges', 'icon': 'judge', 'n': counts['judges'], 'label': _("Judges")},
        {'key': 'rounds', 'icon': 'rounds', 'n': total, 'label': _("Rounds")},
        {'key': 'motions', 'icon': 'motions', 'n': counts['motions'], 'label': _("Motions")},
    ]
    return {
        'title': main, 'accent': accent, 'size': title_size(main) + (' tall' if _NOT_LATIN.search(main) else ''), 'rounds': rounds, 'done': done,
        'left': total - done, 'total': total, 'percent': round(100 * done / total) if total else 0,
        'stats': stats, 'links': links,
        'find': [{'label': x['label'], 'url': x['url'], 'shortcut': x['shortcut']} for x in links], 'main_links': [x for x in links if x['main']][:5],
        'quick': sorted(links, key=lambda x: not x['main'])[:8],
        'groups': [{'title': _(title), 'links': [x for x in links if x['group'] == key]} for key, title in GROUPS
                   if any(x['group'] == key for x in links)],
        'next': next_up(t, pref, links, rounds), 'seats': seats,
        'seat_r': max(5, min(15, round(230 / total))) if total else 10,
    }
