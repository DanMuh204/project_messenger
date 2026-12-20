"""Local lab CA. No private files in the repository."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import ipaddress
import os
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID

HOME = Path.home() / ".messenger-step8"
PEM = ser.Encoding.PEM


def save(name, data):
    path = HOME / name
    tmp = HOME / (name + ".tmp")
    with open(tmp, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as f:
        f.write(data)
    tmp.replace(path)


def key_bytes(k):
    return k.private_bytes(PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())


def dn(name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def issue(action):
    HOME.mkdir(mode=0o700, exist_ok=True)
    HOME.chmod(0o700)
    now = datetime.now(timezone.utc)

    def builder(k, name, days):
        return (
            x509.CertificateBuilder()
            .subject_name(dn(name))
            .serial_number(x509.random_serial_number())
            .public_key(k.public_key())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=days))
        )

    if not (HOME / "ca.pem").exists():
        if action != "issue" or (HOME / "ca.key").exists():
            raise RuntimeError("Missing CA. Restore matching CA files.")
        root = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        ca = (
            builder(root, "Messenger Development CA", 1095)
            .issuer_name(dn("Messenger Development CA"))
            .add_extension(x509.BasicConstraints(True, 0), True)
            .add_extension(
                x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False
                ),
                True,
            )
            .sign(root, hashes.SHA256())
        )
        save("ca.key", key_bytes(root))
        save("ca.pem", ca.public_bytes(PEM))
    root = ser.load_pem_private_key((HOME / "ca.key").read_bytes(), password=None)
    ca = x509.load_pem_x509_certificate((HOME / "ca.pem").read_bytes())
    if root.public_key().public_numbers() != ca.public_key().public_numbers():
        raise ValueError("Wrong CA key")
    if action == "issue" and (HOME / "server.pem").exists():
        return
    if action == "revoke":
        old = x509.load_pem_x509_certificate((HOME / "server.pem").read_bytes())
        crl = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(ca.subject)
            .last_update(now)
            .next_update(now + timedelta(days=30))
        )
        if (HOME / "ca.crl").exists():
            for item in x509.load_pem_x509_crl((HOME / "ca.crl").read_bytes()):
                if item.serial_number != old.serial_number:
                    crl = crl.add_revoked_certificate(item)
        crl = crl.add_revoked_certificate(
            x509.RevokedCertificateBuilder()
            .serial_number(old.serial_number)
            .revocation_date(now)
            .build()
        )
        save("revoked.crt", old.public_bytes(PEM))
        save("ca.crl", crl.sign(root, hashes.SHA256()).public_bytes(PEM))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (
        builder(key, "localhost", 90)
        .issuer_name(ca.subject)
        .add_extension(x509.BasicConstraints(False, None), True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    x509.DNSName("localhost"),
                    x509.DNSName("proxy.messenger.svc.cluster.local"),
                ]
            ),
            False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(root, hashes.SHA256())
    )
    save("server.pem", cert.public_bytes(PEM) + key_bytes(key))
