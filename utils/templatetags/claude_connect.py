"""{% claude_connect_banner "overview" %}: the "Use NekoTab in Claude" banner.

Only on the hosted NekoTab site (the private portal app is installed there); a
self-hosted install has no public /mcp to point at, so the tag renders nothing."""
from django import template
from django.conf import settings

register = template.Library()

PROMPTS = {
    'overview': ["Add these 24 teams from my spreadsheet",
                 "Make the Round 1 draw and allocate the judges",
                 "Which ballots are still missing?"],
    'config': ["Use BP scoring with speaker scores from 50 to 100",
               "Hide the team tab until the break is announced",
               "Turn on adjudicator feedback from teams"],
}


@register.inclusion_tag('nekotab/_claude_connect_banner.html', takes_context=True)
def claude_connect_banner(context, variant='overview'):
    show = 'portal' in settings.INSTALLED_APPS and 'agent_api' in settings.INSTALLED_APPS
    base = getattr(settings, 'SUBDOMAIN_BASE_DOMAIN', '') or 'nekotab.com'
    return {'show': show, 'variant': variant if variant in PROMPTS else 'overview',
            'prompts': PROMPTS.get(variant, PROMPTS['overview']), 'mcp_url': f"https://{base}/mcp",
            'connectors_url': 'https://claude.ai/settings/connectors'}
