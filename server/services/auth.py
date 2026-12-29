import os
from urllib.parse import urlsplit

from services import environment


def canonical_url(url: str) -> str:
    """Lowercase scheme and host, no trailing slash, no fragment: the form Claude
    sends as the RFC 8707 `resource` parameter and the JWT audience must match."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{netloc}{path}"


def get_auth_provider():
    """AuthKit (WorkOS) OAuth, the only way in. Access tokens are verified against the
    AuthKit JWKS and bound to this server's resource URL (RFC 8707 audience)."""
    from fastmcp.server.auth.providers.workos import AuthKitProvider

    return AuthKitProvider(
        authkit_domain=os.environ["AUTHKIT_DOMAIN"],
        base_url=canonical_url(os.environ["MCP_BASE_URL"]),
        resource_name=environment.display_name(),
    )
