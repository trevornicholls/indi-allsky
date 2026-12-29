"""Display links only. Never use the configured owner for downloads or API calls."""
import re

UPSTREAM = 'https://github.com/aaronwmorris'
_OWNER = re.compile(r'https://github\.com/[a-zA-Z0-9](?:-?[a-zA-Z0-9])*/?')


def valid_base(value):
    return (isinstance(value, str) and len(value) <= len('https://github.com/') + 40
            and _OWNER.fullmatch(value) is not None
            and len(value.rstrip('/').rsplit('/', 1)[1]) <= 39)


def project_url(config):
    base = config.get('GITHUB_LINK_BASE')
    return (base.rstrip('/') if valid_base(base) else UPSTREAM) + '/indi-allsky'
