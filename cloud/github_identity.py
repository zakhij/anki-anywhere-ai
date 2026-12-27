"""Recognise the backup job of one GitHub repository, without a stored key.

GitHub signs a short-lived identity token (OpenID Connect) for a workflow run that asks for one. It names the
repository, the branch and the server it is meant for, so there is no key to create, store or leak. Only runs on the
main branch of the one private repository in BACKUP_REPO and BACKUP_REPO_ID are accepted. The number matters because a
name can be taken over by somebody else after a rename; it never changes: gh api repos/<owner>/<name> --jq .id
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import jwt

ISSUER = "https://token.actions.githubusercontent.com"
EVENTS = ("schedule", "workflow_dispatch")


class Unavailable(Exception):
    """GitHub's keys could not be fetched; says nothing about the token."""


def make_verifier(repo: str, repo_id: str, audience: str,
                  signing_key: Optional[Callable[[str], Any]] = None) -> Callable[[str], bool]:
    """audience: this server's address, e.g. https://my-anki.fly.dev. signing_key is replaced in tests."""
    if not (repo.count("/") == 1 and repo_id.isdigit() and audience.startswith("https://")):
        raise ValueError("BACKUP_REPO needs owner/name, BACKUP_REPO_ID its number, and PUBLIC_HOST must be set")
    if signing_key is None:
        keys = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=10)
        signing_key = lambda token: keys.get_signing_key_from_jwt(token).key  # noqa: E731

    def verify(token: str) -> bool:
        try:
            claims = jwt.decode(token, signing_key(token), algorithms=["RS256"], audience=audience, issuer=ISSUER,
                                leeway=30, options={"require": ["exp", "iat", "aud", "iss"]})
        except jwt.PyJWKClientConnectionError as e:
            raise Unavailable(str(e))
        except jwt.PyJWTError:
            return False
        return (str(claims.get("repository_id")) == repo_id
                and str(claims.get("repository")).lower() == repo.lower()
                and claims.get("repository_visibility") == "private"
                and claims.get("ref") == "refs/heads/main"
                and claims.get("event_name") in EVENTS)

    return verify
