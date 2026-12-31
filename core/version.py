"""
Version information for Comic Library Utilities (CLU)
"""

__version__ = "7.7"

# How CLU identifies itself on every outbound request: indexers, download
# clients, media servers, GitHub, and the metadata providers. Never let a
# request go out as requests' default ``python-requests/x``, which NZBGeek's
# Cloudflare refuses (tests/unit/test_outbound_user_agent.py).
# The exception is a provider whose Cloudflare bot check 403s non-browser
# agents (ComicVine, comics.org): those use models.providers.base's
# DEFAULT_PROVIDER_USER_AGENT instead.
CLU_USER_AGENT = f"CLU/{__version__}"
