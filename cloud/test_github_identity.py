"""Run: uv run --python 3.13 --with-requirements cloud/requirements.txt python -m unittest discover -s cloud -p test_github_identity.py"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "anki-addon", "claude_connector"))
sys.path.insert(0, HERE)
import github_identity  # noqa: E402
import jwt  # noqa: E402
import transfer  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from test_transfer import Base  # noqa: E402

KEY, OTHER_KEY = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
GOOD = {"iss": github_identity.ISSUER, "aud": "https://my-anki.fly.dev", "repository": "me/anki-backup",
        "repository_id": "42", "repository_visibility": "private", "ref": "refs/heads/main", "event_name": "schedule"}


def token(key=KEY, algorithm="RS256", age=0, **changes):
    now = int(time.time()) - age
    claims = {k: v for k, v in {**GOOD, "iat": now, "exp": now + 300, **changes}.items() if v is not None}
    return jwt.encode(claims, key, algorithm=algorithm)


def signed_with_public_key():
    """The classic trick: a password-style signature that uses the public key, which everybody knows."""
    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=")
    pem = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    now = int(time.time())
    body = b64(b'{"alg":"HS256","typ":"JWT"}') + b"." + b64(json.dumps({**GOOD, "iat": now, "exp": now + 300}).encode())
    return (body + b"." + b64(hmac.new(pem, body, hashlib.sha256).digest())).decode()


class IdentityTest(Base):
    def setUp(self):
        super().setUp()
        verify = github_identity.make_verifier("me/anki-backup", "42", GOOD["aud"], lambda t: KEY.public_key())
        self.connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(
            self.b, self.connector, self.data, github=verify)
        self.b.tool_add_note("Default", "Basic", {"Front": "a", "Back": "x"})

    def test_the_backup_job_can_export_and_nothing_else(self):
        self.assertEqual(self.request("GET", "/transfer/export", key=token())[0], 200)
        self.assertEqual(self.request("GET", "/transfer/export", key=token(event_name="workflow_dispatch"))[0], 200)
        self.assertEqual(self.request("POST", "/transfer/import.apkg", b"x", key=token())[0], 403)
        self.assertEqual(self.connector.failures, [])

    def test_everybody_else_is_refused(self):
        wrong = {
            "another repository": token(repository="you/anki-backup", repository_id="43"),
            "a new repository under the old name": token(repository_id="43"),
            "a public repository": token(repository_visibility="public"),
            "another branch": token(ref="refs/heads/x"),
            "a pull request": token(event_name="pull_request"),
            "meant for another server": token(aud="https://other.fly.dev"),
            "another issuer": token(iss="https://evil.example"),
            "expired": token(age=3600),
            "without an end": token(exp=None),
            "signed by somebody else": token(key=OTHER_KEY),
            "not signed": token(key=None, algorithm="none"),
            "signed with the public key as a password": signed_with_public_key(),
        }
        for name, value in wrong.items():
            with self.subTest(name):
                self.connector.failures.clear()
                self.assertEqual(self.request("GET", "/transfer/export", key=value)[0], 401)
                self.assertEqual(len(self.connector.failures), 1)

    def test_github_unreachable_is_not_a_wrong_key(self):
        def down(_):
            raise jwt.PyJWKClientConnectionError("no answer")
        verify = github_identity.make_verifier("me/anki-backup", "42", GOOD["aud"], down)
        self.connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(
            self.b, self.connector, self.data, github=verify)
        self.assertEqual(self.request("GET", "/transfer/export", key=token())[0], 503)
        self.assertEqual(self.connector.failures, [])

    def test_incomplete_settings_are_an_error(self):
        for args in (("anki-backup", "42", GOOD["aud"]), ("me/anki-backup", "", GOOD["aud"]), ("me/anki-backup", "42", "")):
            with self.assertRaises(ValueError):
                github_identity.make_verifier(*args)


del Base  # otherwise unittest would run it here as well

if __name__ == "__main__":
    unittest.main()
