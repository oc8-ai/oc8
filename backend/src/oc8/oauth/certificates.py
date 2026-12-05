"""Key pairs and client assertions for an app that signs in with a certificate.

Some resource APIs accept only app-only tokens issued against a certificate,
not against a client secret. oc8 generates the key pair itself, so the private
key is created inside oc8 and only ever written to the secret store; the admin
is shown the public certificate to register with the identity provider.

The assertion is the standard RFC 7523 client authentication JWT. Its header
carries the certificate's thumbprint twice: `x5t#S256` (RFC 7515) and the older
SHA-1 `x5t`, which some token endpoints still look up the certificate by.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass

import jwt as _pyjwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

#: RFC 7523's client assertion type, sent beside the assertion itself.
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

_KEY_SIZE = 2048
_VALIDITY = dt.timedelta(days=730)
#: Short: the assertion is minted for one token request and never reused.
_ASSERTION_LIFETIME = dt.timedelta(minutes=10)
#: Tolerates a token endpoint whose clock runs slightly behind ours.
_CLOCK_SKEW = dt.timedelta(minutes=1)


def generate_key_pair(common_name: str) -> tuple[str, str]:
    """A new RSA 2048 private key and a self-signed certificate for it, valid
    for two years, both PEM. Returns `(private_key_pem, certificate_pem)`."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=_KEY_SIZE)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(tz=dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(now + _VALIDITY)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    return key_pem, cert_pem


def _der(cert_pem: str) -> bytes:
    return x509.load_pem_x509_certificate(cert_pem.encode()).public_bytes(
        serialization.Encoding.DER
    )


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def thumbprint_s256(cert_pem: str) -> str:
    """The certificate's SHA-256 thumbprint, base64url (the `x5t#S256` value)."""
    return _b64url(hashlib.sha256(_der(cert_pem)).digest())


def thumbprint_sha1(cert_pem: str) -> str:
    """The certificate's SHA-1 thumbprint, base64url (the `x5t` value)."""
    return _b64url(hashlib.sha1(_der(cert_pem), usedforsecurity=False).digest())


def thumbprint_hex(cert_pem: str) -> str:
    """The SHA-1 thumbprint as admin portals list it: upper-case hex, so an
    admin can match the certificate they uploaded against the one oc8 holds."""
    return hashlib.sha1(_der(cert_pem), usedforsecurity=False).hexdigest().upper()


@dataclass(frozen=True)
class CertificateDetails:
    """What an admin needs to match a certificate against the one registered
    with the identity provider."""

    thumbprint: str  # SHA-1, upper-case hex
    thumbprint_s256: str  # SHA-256, base64url
    expires_at: dt.datetime


def describe(cert_pem: str) -> CertificateDetails | None:
    """The certificate parsed once, or None when it cannot be read -- so one
    unreadable stored certificate never breaks a listing that shows it."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
    except ValueError:
        return None
    der = cert.public_bytes(serialization.Encoding.DER)
    return CertificateDetails(
        thumbprint=hashlib.sha1(der, usedforsecurity=False).hexdigest().upper(),
        thumbprint_s256=_b64url(hashlib.sha256(der).digest()),
        expires_at=cert.not_valid_after_utc,
    )


def client_assertion(
    *, client_id: str, token_url: str, private_key_pem: str, certificate_pem: str
) -> str:
    """An RS256 client assertion for one request to `token_url`."""
    now = dt.datetime.now(tz=dt.UTC)
    claims: dict[str, object] = {
        "aud": token_url,
        "iss": client_id,
        "sub": client_id,
        "jti": str(uuid.uuid4()),
        "iat": int(now.timestamp()),
        # Backdated like the certificate's own notBefore, for a token endpoint
        # whose clock runs slightly behind ours.
        "nbf": int((now - _CLOCK_SKEW).timestamp()),
        "exp": int((now + _ASSERTION_LIFETIME).timestamp()),
    }
    headers = {
        "x5t#S256": thumbprint_s256(certificate_pem),
        "x5t": thumbprint_sha1(certificate_pem),
    }
    return _pyjwt.encode(claims, private_key_pem, algorithm="RS256", headers=headers)
