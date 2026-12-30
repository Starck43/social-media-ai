"""Local signing key and synthetic TLS peer for Google widget verification."""

import io
import json
import secrets
import socket
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services.auth import google_identity, social_login


@pytest.fixture
def google_widget(monkeypatch):
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    for provider in ("GOOGLE", "YANDEX"):
        monkeypatch.setattr(social_login.settings, provider + "_AUTH_CLIENT_ID", provider.lower() + "-test-client")
        monkeypatch.setattr(social_login.settings, provider + "_AUTH_CLIENT_SECRET", provider.lower() + "-test-secret")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(kid="fixture-key", alg="RS256", use="sig")
    fixture = SimpleNamespace(hosts=[], connections=[], requests=[], status=200, keys=[jwk])

    def sign(nonce, *, headers=None, signing_key=None, **extra):
        now = int(time.time())
        claims = dict(
            iss="https://accounts.google.com",
            aud="google-test-client",
            sub="test-subject",
            iat=now,
            exp=now + 3600,
            nonce=nonce,
            email_verified=True,
            email="synthetic@example.com",
            name="Лев Яковлев",
            given_name="Lev",
        )
        claims.update(extra)
        return jwt.encode(
            claims, signing_key or key, algorithm="RS256", headers={"kid": "fixture-key", **(headers or {})}
        )

    async def resolve(host):
        fixture.hosts.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    async def connect(host, port, *, _server_hostname):
        fixture.connections.append((host, port, _server_hostname))
        body = json.dumps({"keys": fixture.keys}).encode()
        stream = io.BytesIO(
            f"HTTP/1.1 {fixture.status} Response\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        )

        class Wire:
            def write(self, data):
                fixture.requests.append(data)

            async def drain(self):
                pass

            async def read(self, size):
                return stream.read(size)

            def close(self):
                stream.close()

            async def wait_closed(self):
                pass

        wire = Wire()
        return wire, wire

    fixture.sign = sign
    fixture.subject = secrets.token_hex(12)
    fixture.email = f"t29-{fixture.subject}@example.com"
    # A new genuine key cache per fixture keeps signing keys and failures isolated.
    monkeypatch.setattr(google_identity, "_keys", google_identity._GoogleKeys())
    monkeypatch.setattr(google_identity, "_resolve", resolve)
    monkeypatch.setattr(google_identity, "_open_tls_to_ip", connect)
    return fixture
