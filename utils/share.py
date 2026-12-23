"""Tag the NekoTab links we hand out, so visits show where they came from.

A link pasted into WhatsApp or Discord arrives with no referrer, and so it looks like
a direct visit. UTM tags (``utm_source``, ``utm_medium``, ``utm_campaign``) say where it
came from instead. They go only on links that leave NekoTab, never on links within it,
and never on private, account or admin pages.
"""
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings

#: Paths that are never tagged: personal links, sign-in, payments, dashboards.
PRIVATE_PARTS = ('privateurls', '/accounts/', '/oauth', '/admin', '/premium', '/unsubscribe', '/api/',
                 '/mcp', '/portal/', '/me/', '/emet/api', '/analytics/', '/agent/', '/bkash', '/checkin')


def _own_host(host):
    host = (host or '').lower().split(':', 1)[0]
    bases = {b.lower() for b in (getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', ''), 'nekotab.com') if b}
    return any(host == b or host.endswith('.' + b) for b in bases)


def tag_url(url, source, medium='share', campaign=''):
    """``url`` with UTM tags, or unchanged when it is not a public NekoTab page or is tagged already."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.scheme not in ('http', 'https') or not _own_host(parts.netloc):
        return url
    path = parts.path or '/'
    if any(p in path for p in PRIVATE_PARTS):
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.startswith('utm_') for k, _ in query):
        return url
    tags = [('utm_source', source), ('utm_medium', medium)] + ([('utm_campaign', campaign)] if campaign else [])
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query + tags), parts.fragment))


_LINK = re.compile(r'https?://[^\s<>"\')\]]+')


def tag_links(text, source, medium='share', campaign=''):
    """Tag every public NekoTab link in a message (WhatsApp, Discord, a copied draw)."""
    if not text:
        return text

    def one(m):
        url = m.group(0)
        tail = ''
        while url and url[-1] in '.,;:!?':  # sentence punctuation is not part of the link
            url, tail = url[:-1], url[-1] + tail
        return tag_url(url, source, medium, campaign) + tail
    return _LINK.sub(one, text)


def public_tournament_url(tournament, path=''):
    """The tournament's public address: its subdomain when those are on, else /<slug>/."""
    base = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '')
    if getattr(settings, 'SUBDOMAIN_TOURNAMENTS_ENABLED', False) and base:
        return f"https://{tournament.slug}.{base}/{path.lstrip('/')}"
    site = (getattr(settings, 'SITE_BASE_URL', '') or 'https://nekotab.com').rstrip('/')
    return f"{site}/{tournament.slug}/{path.lstrip('/')}"
