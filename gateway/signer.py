"""SuperAgent gateway request signing (reverse-engineered protocol, sign version v1).

Every upstream request carries two chained HMAC-SHA256 values:

    mac1 = hex(HMAC_SHA256(key=jwt_third_segment(token),
                           msg=superagent-auth-v1/token/install_id/ts/nonce))
    sig  = hex(HMAC_SHA256(key=mac1,
                           msg=superagent-auth-v1\nMETHOD\nURI\nts\nnonce\napp_version\nsha256(body)))

All hex digests are lower-case ASCII. The token passed as a message field is the full
credential (`tenant:jwt`), while the first HMAC key is only the JWT signature segment.
"""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass

SCHEME = "superagent-auth-v1"
DEFAULT_APP_VERSION = "3.2.0"


def jwt_third_segment(token: str) -> str:
    """Return the JWT signature segment, or the token unchanged when it is not a JWT."""
    parts = token.split(".")
    return parts[2] if len(parts) == 3 else token


def hmac_hex(key: str, message: str) -> str:
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Credentials:
    token: str
    device_id: str = ""
    install_id: str = ""
    app_version: str = DEFAULT_APP_VERSION


def sign_headers(
    creds: Credentials,
    method: str,
    request_uri: str,
    body: bytes = b"",
    *,
    timestamp: str | None = None,
    nonce: str | None = None,
    app_version: str | None = None,
) -> dict[str, str]:
    """Build the signed SuperAgent headers for one concrete HTTP request."""
    if not creds.token or not creds.install_id:
        raise ValueError("token and install_id are required for SuperAgent signing")
    if not request_uri.startswith("/"):
        raise ValueError("request_uri must start with '/'")
    ts = timestamp if timestamp is not None else str(int(time.time()))
    nonce = nonce if nonce is not None else str(uuid.uuid4())
    version = app_version or creds.app_version or DEFAULT_APP_VERSION
    body_hash = hashlib.sha256(body or b"").hexdigest()

    first_message = "/".join((SCHEME, creds.token, creds.install_id, ts, nonce))
    first_mac = hmac_hex(jwt_third_segment(creds.token), first_message)

    second_message = "\n".join(
        (SCHEME, method.upper(), request_uri, ts, nonce, version, body_hash)
    )
    signature = hmac_hex(first_mac, second_message)

    headers = {
        "X-Token": creds.token,
        "X-SuperAgent-Timestamp": ts,
        "X-SuperAgent-Nonce": nonce,
        "X-SuperAgent-Install-Id": creds.install_id,
        "X-SuperAgent-Sign-Version": "v1",
        "X-SuperAgent-Signature": signature,
        "X-App-Version": version,
    }
    if creds.device_id:
        headers["X-SuperAgent-Device-Id"] = creds.device_id
    return headers
