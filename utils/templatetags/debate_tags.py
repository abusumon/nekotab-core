import os
import re
from datetime import datetime, timedelta
from random import randint

from django import template
from django.conf import settings
from django.template.base import kwarg_re, TemplateSyntaxError, Variable
from django.template.defaulttags import URLNode

from draw.types import DebateSide
from tournaments.utils import get_side_name
from users.permissions import has_permission

register = template.Library()
STATIC_PATH = settings.MEDIA_ROOT
version_cache = {}

rx = re.compile(r'^(.*)\.(.*?)$')


@register.simple_tag
def version(path_string, base_url=settings.MEDIA_URL):

    if not hasattr(
            settings,
            'ENABLE_MEDIA_VERSIONING') or not settings.ENABLE_MEDIA_VERSIONING:
        return base_url + path_string

    try:
        if path_string in version_cache:
            mtime = version_cache[path_string]
        else:
            mtime = os.path.getmtime(os.path.join(settings.MEDIA_ROOT,
                                                  path_string))
            version_cache[path_string] = mtime

        return base_url + rx.sub(r'\1.%d.\2' % mtime, path_string)
    except Exception:
        return base_url + path_string


@register.simple_tag(takes_context=True)
def tournament_side_names(context, name_type):
    side_names = [get_side_name(context['tournament'], DebateSide.AFF, name_type),
                  get_side_name(context['tournament'], DebateSide.NEG, name_type)]
    return side_names


@register.simple_tag(takes_context=True)
def debate_team_side_name(context, debate_team):
    # If returned directly from the object it will have to lookup tournament
    return debate_team.get_side_name(context['tournament'])


class TournamentURLNode(URLNode):

    def __init__(self, view_name, args, kwargs, asvar):
        self._args = args      # static copy, as we modify self.args in render()
        self._kwargs = kwargs
        super().__init__(view_name, args, kwargs, asvar)

    def render(self, context):
        """Add the tournament in the context to the arguments, then render as
        usual. When the request is served via a tournament subdomain, strip
        the /<slug>/ prefix from the generated URL so that links stay relative
        to the subdomain root (e.g. /motions/ instead of /slug/motions/)."""

        try:
            tournament_slug = context['tournament'].slug
        except KeyError:
            raise TemplateSyntaxError("tournamenturl can only be used in contexts with a tournament")
        tournament_slug_str = tournament_slug
        tournament_slug = Variable("'" + tournament_slug + "'")
        self.args = list(self._args)
        self.kwargs = dict(self._kwargs)

        if self.kwargs:
            self.kwargs['tournament_slug'] = tournament_slug
        else:
            self.args.insert(0, tournament_slug)

        result = super().render(context)

        # If we're on a tournament subdomain, strip the slug prefix from paths
        request = context.get('request')
        subdomain = getattr(request, 'subdomain_tournament', None) if request else None
        if subdomain and subdomain == tournament_slug_str:
            prefix = f'/{tournament_slug_str}/'
            if self.asvar:
                val = context.get(self.asvar, '')
                if isinstance(val, str) and val.startswith(prefix):
                    context[self.asvar] = '/' + val[len(prefix):]
                return result
            else:
                if isinstance(result, str) and result.startswith(prefix):
                    return '/' + result[len(prefix):]

        return result


class TournamentAbsoluteURLNode(TournamentURLNode):
    def render(self, context):
        path = super(TournamentAbsoluteURLNode, self).render(context)
        if self.asvar:
            context[self.asvar] = context['request'].build_absolute_uri(context[self.asvar])
            return path
        else:
            return context['request'].build_absolute_uri(path)


class RoundURLNode(URLNode):

    def __init__(self, view_name, args, kwargs, asvar):
        # Pull round out of the arguments, then let URLNode do the rest.
        if "round" in kwargs:
            self.round = kwargs.pop("round")
        elif len(args) > 0:
            self.round = args.pop(0)
        else:
            self.round = None  # None means take from context
        self._args = args      # static copy, as we modify self.args in render()
        self._kwargs = kwargs

        super().__init__(view_name, args, kwargs, asvar)

    def render(self, context):
        """Add the round to the arguments, then render as usual.
        Strip slug prefix when served via tournament subdomain."""

        round = self.round.resolve(context) if self.round else context['round']
        tournament_slug_str = round.tournament.slug
        tournament_slug = Variable("'" + tournament_slug_str + "'")
        round_seq = Variable("'%d'" % round.seq)
        self.args = list(self._args)
        self.kwargs = dict(self._kwargs)

        if self.kwargs:
            self.kwargs['tournament_slug'] = tournament_slug
            self.kwargs['round_seq'] = round_seq
        else:
            self.args = [tournament_slug, round_seq] + self.args

        result = super().render(context)

        # Strip slug prefix on subdomain
        request = context.get('request')
        subdomain = getattr(request, 'subdomain_tournament', None) if request else None
        if subdomain and subdomain == tournament_slug_str:
            prefix = f'/{tournament_slug_str}/'
            if self.asvar:
                val = context.get(self.asvar, '')
                if isinstance(val, str) and val.startswith(prefix):
                    context[self.asvar] = '/' + val[len(prefix):]
                return result
            else:
                if isinstance(result, str) and result.startswith(prefix):
                    return '/' + result[len(prefix):]

        return result


def get_url_args(parser, token):
    """Helper function, returns the arguments necessary to construct a URL node.
    This code is copied directly from `url` in django/template/defaulttags.py,
    except that instead of constructing a URL node with the identified
    parameters, it simply returns the parameters in a tuple.
    """

    bits = token.split_contents()
    if len(bits) < 2:
        raise TemplateSyntaxError("'%s' takes at least one argument, the name of a url()." % bits[0])
    viewname = parser.compile_filter(bits[1])
    args = []
    kwargs = {}
    asvar = None
    bits = bits[2:]
    if len(bits) >= 2 and bits[-2] == 'as':
        asvar = bits[-1]
        bits = bits[:-2]

    if len(bits):
        for bit in bits:
            match = kwarg_re.match(bit)
            if not match:
                raise TemplateSyntaxError("Malformed arguments to url tag")
            name, value = match.groups()
            if name:
                kwargs[name] = parser.compile_filter(value)
            else:
                args.append(parser.compile_filter(value))

    return viewname, args, kwargs, asvar


@register.tag
def tournamenturl(parser, token):
    """Returns an absolute URL given the matching view for the given tournament,
    or the tournament in the context if no tournament is given."""
    args = get_url_args(parser, token)
    return TournamentURLNode(*args)


@register.tag
def tournament_absurl(parser, token):
    args = get_url_args(parser, token)
    return TournamentAbsoluteURLNode(*args)


@register.tag
def roundurl(parser, token):
    """Returns an absolute URL given the matching view for the given tournament
    and round, or the tournament and round in the context if no tournament is
    given."""
    args = get_url_args(parser, token)
    return RoundURLNode(*args)


@register.simple_tag
def tournament_indexable(tournament):
    """Whether search engines should index this tournament's pages: the same content
    threshold as its home page (listed, with teams and results). Unlisted or empty
    tournaments were noindex on the home page but indexable everywhere else, which
    filled Search Console with thousands of thin "crawled, not indexed" and
    duplicate pages. Cached for 15 minutes; True when the NekoTab content app is absent."""
    if tournament is None or not getattr(tournament, 'pk', None):
        return True
    from django.core.cache import cache
    key = 'seo:indexable:%s' % tournament.pk
    value = cache.get(key)
    if value is None:
        try:
            from content.templatetags.content_tags import content_threshold_met
        except ImportError:
            return True
        try:
            value = bool(content_threshold_met(tournament))
        except Exception:
            value = True
        cache.set(key, value, 900)
    return value


@register.simple_tag(takes_context=True)
def person_display_name(context, person):
    # If returned directly from the object it will have to lookup tournament
    if person is None:
        # e.g. a ballot position whose speaker was never filled in or was deleted later:
        # show a dash rather than 500 the whole scoresheet page.
        return "—"
    return person.get_public_name(context['tournament'])


@register.filter
def next_value(value, arg):
    try:
        return value[int(arg) + 1]
    except Exception:
        return None


@register.filter
def prev_value(value, arg):
    try:
        return value[int(arg) - 1]
    except Exception:
        return None


@register.filter(name='times')
def times(number):
    return list(range(number))


@register.simple_tag
def divide_to_int(number_a, number_b):
    try:
        return int(int(number_a) / int(number_b))
    except (ValueError, ZeroDivisionError):
        return None


@register.simple_tag
def get_unit(type):
    return "promotions/" + type + "-unit-" + str(randint(0, 1)) + ".jpg"


@register.simple_tag
def percentage(number_a, number_b):
    if number_b > 0:
        return number_a / number_b * 100 # Used for progress bars
    else:
        return 0


@register.filter
def subtract(value, arg):
    return value - arg # Used in BP Motion Stats


@register.filter(name='abbreviatename')
def abbreviatename(name):
    """Takes a two-part name and returns an abbreviation like 'E.Lučić'."""
    parts = name.split(" ")
    return "%s.%s" % (parts[0][:5], parts[-1][:5]) # Used for barcodes


@register.simple_tag
def prep_time():
    return (datetime.now() + timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M')


@register.simple_tag(takes_context=True)
def haspermission(context, permission):
    # If returned directly from the object it will have to lookup tournament
    return has_permission(context['user'], permission, context['tournament'])


@register.filter(name='get_item')
def get_item(dictionary, key):
    """Look up a value in a dict by key. Tries both the raw key and str(key)."""
    if not isinstance(dictionary, dict):
        return None
    return dictionary.get(key, dictionary.get(str(key), None))


# --- "Translate to English" for motions in other languages -------------------

_EN_WORDS = frozenset(
    'the this house would believes believe that should regrets supports opposes prefers in of a an to and is be as '
    'not ought for on with are it its we has have more than all by or at from their who will which what when'.split())
_FOREIGN_WORDS = frozenset(
    'esta este casa que los las el la del de en una un uno por para con como cree lamenta apoya prefiere '
    'um uma os das dos não nao é e para com esta casa '
    'le les des du une est cette chambre pour avec dans '
    'der die das und ist nicht ein eine dieses haus mit für '
    'ini yang dan untuk akan dengan tidak dewan percaya menyesali mendukung '
    'ang ng sa mga na ay kapulungan'.split())


def is_non_english(text):
    """A rough guess: mostly non-Latin script, or more common Spanish,
    Portuguese, French, German, Malay/Indonesian or Filipino words than English ones."""
    import re as _re
    words = _re.findall(r"[^\W\d_]+", (str(text or '')).lower())
    if not words:
        return False
    latin = sum(1 for w in words if w.isascii() or all('a' <= c <= 'z' or c in 'áéíóúàâêôãõçüöäñ' for c in w))
    if latin / len(words) < 0.5:
        return True
    english = sum(1 for w in words if w in _EN_WORDS)
    foreign = sum(1 for w in words if w in _FOREIGN_WORDS)
    return foreign >= 2 and foreign > english


@register.filter(name='non_english')
def non_english(text):
    return is_non_english(text)


@register.simple_tag
def translate_url(text, extra=''):
    """Google Translate, auto-detected source language, into English."""
    from urllib.parse import quote
    from django.utils.html import strip_tags
    body = str(text or '').strip()
    extra = strip_tags(str(extra or '')).strip()
    if extra:
        body = f"{body}\n\n{extra}"
    return 'https://translate.google.com/?sl=auto&tl=en&op=translate&text=' + quote(body[:4500])
