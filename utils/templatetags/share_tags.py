from django import template

from utils.share import tag_url

register = template.Library()


@register.filter
def utm(url, spec):
    """{{ url|utm:"whatsapp,share,weekly" }}: source, then optional medium and campaign."""
    source, medium, campaign = (list(str(spec).split(',')) + ['share', ''])[:3]
    return tag_url(str(url or ''), source.strip(), medium.strip() or 'share', campaign.strip())
