"""Ways to log in to the Search Console API.

Two options:

1. Service account (best for scheduled jobs). Create a service account in
   Google Cloud, download its JSON key, and add the service account's email
   as a user on the Search Console property.

2. OAuth (signs in as you). Create an OAuth client of type "Desktop app" in
   Google Cloud and download the client secrets JSON. The first run opens a
   sign-in page; the token is then saved and refreshed automatically.
   Needs the optional dependency: ``pip install gsc-connector[oauth]``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Sequence

from google.auth.transport.requests import AuthorizedSession, Request

READONLY_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
FULL_SCOPE = "https://www.googleapis.com/auth/webmasters"
DEFAULT_SCOPES = (READONLY_SCOPE,)

ENV_SERVICE_ACCOUNT = "GSC_SERVICE_ACCOUNT_FILE"
ENV_OAUTH_CLIENT = "GSC_OAUTH_CLIENT_SECRETS"
ENV_OAUTH_TOKEN = "GSC_OAUTH_TOKEN_FILE"


def service_account_session(
    key_file: str,
    *,
    subject: Optional[str] = None,
    scopes: Sequence[str] = DEFAULT_SCOPES,
) -> AuthorizedSession:
    """Session that logs in with a service account key file.

    ``subject`` is only for Google Workspace domain-wide delegation, where the
    service account acts as a named user.
    """
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(key_file, scopes=list(scopes))
    if subject:
        creds = creds.with_subject(subject)
    return AuthorizedSession(creds)


def oauth_session(
    client_secrets_file: str,
    *,
    token_file: str = "token.json",
    scopes: Sequence[str] = DEFAULT_SCOPES,
    open_browser: bool = True,
) -> AuthorizedSession:
    """Session that logs in as a Google user via OAuth, caching the token."""
    from google.oauth2.credentials import Credentials

    creds = None
    token_path = Path(token_file)
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), list(scopes))

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    elif not creds or not creds.valid:
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow
        except ImportError as exc:  # pragma: no cover - depends on install
            raise RuntimeError(
                "OAuth login needs google-auth-oauthlib. Install it with: pip install 'gsc-connector[oauth]'"
            ) from exc
        flow = InstalledAppFlow.from_client_secrets_file(client_secrets_file, list(scopes))
        creds = flow.run_local_server(port=0, open_browser=open_browser)

    token_path.write_text(creds.to_json())
    try:
        os.chmod(token_path, 0o600)
    except OSError:  # pragma: no cover - e.g. Windows
        pass
    return AuthorizedSession(creds)


def session_from_env(scopes: Sequence[str] = DEFAULT_SCOPES) -> AuthorizedSession:
    """Pick a login method from environment variables.

    - GSC_SERVICE_ACCOUNT_FILE: path to a service account key, or
    - GSC_OAUTH_CLIENT_SECRETS (+ optional GSC_OAUTH_TOKEN_FILE): OAuth client.
    """
    key_file = os.environ.get(ENV_SERVICE_ACCOUNT)
    if key_file:
        return service_account_session(key_file, scopes=scopes)
    client_file = os.environ.get(ENV_OAUTH_CLIENT)
    if client_file:
        token_file = os.environ.get(ENV_OAUTH_TOKEN, "token.json")
        return oauth_session(client_file, token_file=token_file, scopes=scopes)
    raise RuntimeError(
        f"No credentials found. Set {ENV_SERVICE_ACCOUNT} to a service account key file, "
        f"or {ENV_OAUTH_CLIENT} to an OAuth client secrets file."
    )
