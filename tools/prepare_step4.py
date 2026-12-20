#!/usr/bin/env python3
"""Create stable Auth keys and the internal service secret, never print secrets."""

from pathlib import Path
import secrets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def prepare(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    private, public = directory / "auth-private.pem", directory / "auth-public.pem"
    if private.exists():
        key = serialization.load_pem_private_key(private.read_bytes(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("Invalid existing Auth private key")
    else:
        if public.exists():
            raise ValueError(
                "Public Auth key exists without private key; restore the private key"
            )
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with private.open("xb") as f:
            f.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
    encoded = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    if public.exists() and public.read_bytes() != encoded:
        raise ValueError("Existing public key does not match private key")
    public.write_bytes(encoded)
    internal = directory / "internal-auth.secret"
    if not internal.exists():
        with internal.open("x") as f:
            f.write(secrets.token_urlsafe(48) + "\n")
    if len(internal.read_text().strip()) < 32:
        raise ValueError("Internal secret is too short")
    # The parent is 0700; only individual files are mounted into authorized containers.
    # Readable mount files allow the non-root UID 10001 to read the intended secret.
    for file in (private, public, internal):
        file.chmod(0o644)


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parents[1] / "dev-secrets")
    print("Auth key pair and service secret are ready (existing keys retained).")
