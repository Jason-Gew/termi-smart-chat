"""Ephemeral TLS 1.3 certificates and channel-bound HMAC helpers for P2P file transfer."""

from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID

_P2P_AUTH_INFO = b"tsc/p2p-file-auth/v1"


@dataclass(frozen=True)
class EphemeralCert:
    certificate: x509.Certificate
    private_key: ec.EllipticCurvePrivateKey
    fingerprint: str  # lowercase hex SHA-256 of DER-encoded certificate


def cert_fingerprint(certificate: x509.Certificate) -> str:
    return hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()


def generate_ephemeral_cert() -> EphemeralCert:
    """Generate an in-memory self-signed ECDSA P-256 X.509 certificate valid for 24 hours."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tsc.local")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=24))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("tsc.local")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return EphemeralCert(certificate=cert, private_key=key, fingerprint=cert_fingerprint(cert))


def derive_p2p_auth_key(session_key: bytes, offer_nonce: bytes, answer_nonce: bytes) -> bytes:
    """Derive a per-transfer authentication key bound to the E2EE session key and both nonces."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=offer_nonce + answer_nonce,
        info=_P2P_AUTH_INFO,
    ).derive(session_key)


def compute_client_mac(auth_key: bytes, file_uuid: str, server_cert_fp: str) -> bytes:
    msg = b"c|" + file_uuid.encode("utf-8") + b"|" + server_cert_fp.lower().encode("ascii")
    return hmac.new(auth_key, msg, hashlib.sha256).digest()


def compute_server_mac(auth_key: bytes, file_uuid: str, server_cert_fp: str, resume_offset: int) -> bytes:
    msg = (
        b"s|"
        + file_uuid.encode("utf-8")
        + b"|"
        + server_cert_fp.lower().encode("ascii")
        + b"|"
        + struct.pack("!Q", resume_offset)
    )
    return hmac.new(auth_key, msg, hashlib.sha256).digest()


def verify_mac(expected: bytes, actual: bytes) -> bool:
    return len(expected) == len(actual) and hmac.compare_digest(expected, actual)
