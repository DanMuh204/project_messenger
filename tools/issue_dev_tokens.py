#!/usr/bin/env python3
"""Create development RSA keys and short-lived fixture tokens, never print JWTs."""

import argparse
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

USERS = {
    "USER_A_TOKEN": "5725a908-8c45-43c5-8f0d-86324c838cf4",
    "USER_B_TOKEN": "df9b924b-292e-4901-b5a8-8342c78c012e",
    "USER_C_TOKEN": "a38b07e8-6eac-4b52-9d61-94f3c6e38573",
}
ROOT = Path(__file__).resolve().parents[1]


def write_file(path: Path, data: bytes, mode: int) -> None:
    # Restrictive permissions apply from creation, not just after the write.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)


def issue(directory: Path, ttl: int = 3600) -> datetime:
    directory.mkdir(parents=True, exist_ok=True)
    private_path = directory / "jwt-private.pem"
    if private_path.exists():
        private = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
        if not isinstance(private, rsa.RSAPrivateKey):
            raise ValueError("Existing development key is not an RSA private key")
        private_path.chmod(0o600)
    else:
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        write_file(private_path, private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ), 0o600)
    write_file(directory / "jwt-public.pem", private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ), 0o644)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=ttl)
    lines = []
    for name, subject in USERS.items():
        token = jwt.encode({
            "sub": subject, "iat": now, "exp": expires,
            "iss": os.getenv("JWT_ISSUER", "messenger-auth"),
            "aud": os.getenv("JWT_AUDIENCE", "messenger-api"),
        }, private, algorithm="RS256")
        lines.append(f"{name}={token}\n")
    write_file(directory / "tokens.env", "".join(lines).encode(), 0o600)
    return expires


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / "dev-secrets")
    parser.add_argument("--ttl-seconds", type=int, default=3600)
    args = parser.parse_args()
    if args.ttl_seconds <= 0:
        parser.error("--ttl-seconds must be positive")
    expiration = issue(args.directory, args.ttl_seconds)
    print(f"Development tokens saved. Expires at {expiration.isoformat()}")
