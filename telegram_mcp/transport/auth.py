"""HTTP bearer authentication using the MCP SDK's middleware."""

import hmac
import os

from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware


class StaticTokenVerifier:
    def __init__(self, token):
        if len(token) < 32 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError(
                "TELEGRAM_MCP_HTTP_TOKEN must contain at least 32 printable ASCII characters"
            )
        self.token = token
        # Persist only an opaque, purpose-specific identity for this credential.
        binding = hmac.digest(token.encode(), b"telegram-mcp/webhook-owner/v1", "sha256")
        self.principal = "telegram-mcp-owner-" + binding.hex()

    async def verify_token(self, token):
        if not hmac.compare_digest(token.encode(), self.token.encode()):
            return None
        return AccessToken(
            token=token, client_id=self.principal, subject=self.principal, scopes=[]
        )


def principal(request):
    if request is None:
        return None
    user = request.scope.get("user")
    owner = getattr(request.app.state, "telegram_static_principal", None)
    if not isinstance(user, AuthenticatedUser) or user.access_token.subject != owner:
        return None
    return owner


def with_http_auth(app, server, paths, *, oauth=None):
    token = os.getenv("TELEGRAM_MCP_HTTP_TOKEN")
    if token is None and oauth is None:
        return app
    if getattr(server, "_token_verifier", None) is not None:
        raise ValueError(
            "Configure either static HTTP authentication or SDK authentication, not both"
        )
    static = StaticTokenVerifier(token) if token is not None else None
    verifier = static
    metadata_url = None
    if oauth is not None:
        from telegram_mcp.transport.github_oauth import CombinedTokenVerifier

        mcp_path = paths[0]
        oauth_routes = oauth.get_routes(mcp_path)
        app.routes.extend(oauth_routes)
        app.state.telegram_oauth_paths = frozenset(route.path for route in oauth_routes)
        metadata_url = build_resource_metadata_url(
            AnyHttpUrl(f"{str(oauth.base_url).rstrip('/')}{mcp_path}")
        )
        verifier = CombinedTokenVerifier(static, oauth)
    app.state.telegram_static_principal = static.principal if static else None
    app.user_middleware.insert(
        0, Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(verifier))
    )
    for route in app.routes:
        if route.path in paths:
            route.app = RequireAuthMiddleware(
                route.app, required_scopes=[], resource_metadata_url=metadata_url
            )
    return app
