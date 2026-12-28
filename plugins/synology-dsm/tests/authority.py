"""Makes certificates: those that a device signs itself, and those of an authority that a test trusts."""

import ssl
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

PEM = serialization.Encoding.PEM
type Made = tuple[ssl.SSLContext, str]
"""What a server needs, and the fingerprint of its certificate."""


def self_signed(*names: str) -> Made:
    """A device makes its certificate itself."""
    key = ec.generate_private_key(ec.SECP256R1())
    return _served(key, _signed(key, "device", key, "device", [*map(x509.DNSName, names), _HERE]))


class Authority:
    def __init__(self) -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._certificate = _signed(self._key, "authority", self._key, "authority", None)

    def signed(self, *names: str, is_expired: bool = False) -> Made:
        key = ec.generate_private_key(ec.SECP256R1())
        alternatives = [x509.DNSName(name) for name in names]
        return _served(key, _signed(key, "server", self._key, "authority", alternatives, is_expired=is_expired))

    @contextmanager
    def trusted(self) -> Generator[None]:
        """Makes it the only authority that this computer knows."""
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory, "authority.pem")
            file.write_bytes(self._certificate.public_bytes(PEM))
            with patch.dict("os.environ", SSL_CERT_FILE=str(file), SSL_CERT_DIR=directory):
                yield


_HERE = x509.IPAddress(ip_address("127.0.0.1"))


def _signed(
    key: ec.EllipticCurvePrivateKey,
    name: str,
    signer: ec.EllipticCurvePrivateKey,
    signer_name: str,
    alternatives: Sequence[x509.GeneralName] | None,
    *,
    is_expired: bool = False,
) -> x509.Certificate:
    """The certificate of an authority when there are no alternative names."""
    is_authority = alternatives is None
    end = datetime.now(UTC) + timedelta(days=-1 if is_expired else 1)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, signer_name)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(end - timedelta(days=2))
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=is_authority, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False)
    )
    if alternatives is None:
        usage = dict.fromkeys(
            (
                "digital_signature",
                "content_commitment",
                "key_encipherment",
                "data_encipherment",
                "key_agreement",
                "encipher_only",
                "decipher_only",
            ),
            False,
        )
        builder = builder.add_extension(x509.KeyUsage(**usage, key_cert_sign=True, crl_sign=True), critical=True)
    else:
        builder = builder.add_extension(x509.SubjectAlternativeName(alternatives), critical=False)
    return builder.sign(signer, hashes.SHA256())


def _served(key: ec.EllipticCurvePrivateKey, certificate: x509.Certificate) -> Made:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        chain = Path(directory, "chain.pem")
        private = key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        chain.write_bytes(private + certificate.public_bytes(PEM))
        context.load_cert_chain(chain)
    return context, certificate.fingerprint(hashes.SHA256()).hex()
