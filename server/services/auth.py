import hmac
import os
from urllib.parse import urlsplit

from fastmcp.server.auth.auth import AccessToken, TokenVerifier


class StaticBearerTokenVerifier(TokenVerifier):
    """The legacy single static bearer token (the original connector).

    Kept beside AuthKit until the OAuth connector passes the client test
    matrix. A valid token resolves to the owner (claim `lifedb_owner`);
    it is compared in constant time.
    """

    def __init__(self, token: str):
        super().__init__()
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self._token):
            return AccessToken(
                token=token,
                client_id="personal-db-owner",
                scopes=[],
                claims={"lifedb_owner": True},
            )
        return None


def canonical_url(url: str) -> str:
    """Lowercase scheme and host, no trailing slash, no fragment: the form Claude
    sends as the RFC 8707 `resource` parameter and the JWT audience must match."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{netloc}{path}"


def get_auth_mode() -> str:
    """static (legacy token only), multi (AuthKit beside the static token) or oauth (AuthKit only)."""
    mode = os.environ.get("AUTH_MODE", "static").lower()
    if mode not in {"static", "multi", "oauth"}:
        raise ValueError(f"AUTH_MODE must be static, multi or oauth, got {mode!r}")
    return mode


def get_auth_provider():
    mode = get_auth_mode()
    static = StaticBearerTokenVerifier(os.environ["MCP_BEARER_TOKEN"]) if mode != "oauth" else None
    if mode == "static":
        return static

    from fastmcp.server.auth import MultiAuth
    from fastmcp.server.auth.providers.workos import AuthKitProvider

    authkit = AuthKitProvider(
        authkit_domain=os.environ["AUTHKIT_DOMAIN"],
        base_url=canonical_url(os.environ["MCP_BASE_URL"]),
        resource_name="LifeDB",
    )
    if static is None:
        return authkit
    return MultiAuth(server=authkit, verifiers=[static])
