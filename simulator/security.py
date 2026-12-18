"""
What the charger holds for the OCPP 1.6 security extension (whitepaper edition 3)
and ISO 15118 Plug & Charge: its security profile, the root certificates it trusts,
its keys and certificates, and the TLS settings of a connection.

Written apart from the server's PKI on purpose, so that a mistake there shows here.
"""

import hashlib
import logging
import os
import ssl
import tempfile
from datetime import datetime, timezone

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

# Types a charger reports, of the whitepaper and of ISO 15118
CS_ROOT = "CentralSystemRootCertificate"
MANUFACTURER_ROOT = "ManufacturerRootCertificate"
V2G_ROOT = "V2GRootCertificate"
MO_ROOT = "MORootCertificate"
V2G_CHAIN = "V2GCertificateChain"
ROOT_TYPES = (CS_ROOT, MANUFACTURER_ROOT, V2G_ROOT, MO_ROOT)
MAX_CERTIFICATES = 20  # CertificateStoreMaxLength


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def load_pem_chain(text):
    """The certificates in PEM text; ValueError if there are none."""
    return x509.load_pem_x509_certificates(text.encode())


def _key_bits(public_key):
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)


def hash_data(cert, issuer):
    """certificateHashData (RFC 6960 CertID) with SHA256."""
    return {
        "hashAlgorithm": "SHA256",
        "issuerNameHash": hashlib.sha256(cert.issuer.public_bytes()).hexdigest(),
        "issuerKeyHash": hashlib.sha256(_key_bits(issuer.public_key())).hexdigest(),
        "serialNumber": format(cert.serial_number, "x"),
    }


def same_hash_data(a, b):
    return (
        (a.get("serialNumber") or "").lower().lstrip("0") == (b.get("serialNumber") or "").lower().lstrip("0")
        and (a.get("issuerNameHash") or "").lower() == (b.get("issuerNameHash") or "").lower()
        and (a.get("issuerKeyHash") or "").lower() == (b.get("issuerKeyHash") or "").lower()
    )


def _issued_by(cert, issuer):
    try:
        cert.verify_directly_issued_by(issuer)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


class Security:
    def __init__(self, options, config):
        self.options = options
        self.config = config  # the charger's configuration keys (SecurityProfile, CpoName)
        self.roots = []  # (type, certificate)
        self.cp_key = None  # key and chain of the charge point certificate (profile 3)
        self.cp_chain = []
        self.v2g_key = None  # ISO 15118: key and chain towards cars
        self.v2g_chain = []
        self.pending = {}  # kind: key of a request that is waiting for its certificate
        self._files = tempfile.mkdtemp(prefix=f"ocpp-{options.id}-")
        self.fallback = None  # profile to return to if the new one fails (A05.FR.07)

    # ---- Profile ----

    @property
    def profile(self):
        return int(self.config["SecurityProfile"][0])

    @profile.setter
    def profile(self, value):
        self.config["SecurityProfile"][0] = str(value)

    def check_profile(self, value, has_password):
        """Whether ChangeConfiguration SecurityProfile=value can be accepted (A05.FR.02-04)."""
        try:
            value = int(value)
        except ValueError:
            return False
        if value not in (1, 2, 3) or value <= self.profile:
            return False  # never lower over OCPP (A00.FR.005)
        if value in (1, 2) and not has_password:
            return False
        if value >= 2 and not self.trusted(CS_ROOT):
            return False
        if value == 3 and not self.cp_chain:
            return False
        return True

    def url(self, profile):
        base = self.options.tls_url if profile >= 2 else self.options.url
        return f"{base.rstrip('/')}/{self.options.id}"

    def ssl_context(self, profile):
        """TLS 1.2 or later, trusting our installed central system roots (A00.FR.312, .301)."""
        if profile < 2:
            return None
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata="".join(pem(c) for c in self.trusted(CS_ROOT)))
        if profile == 3:
            cert_path = os.path.join(self._files, "cp.pem")
            key_path = os.path.join(self._files, "cp.key")
            with open(cert_path, "w") as f:
                f.write("".join(pem(c) for c in self.cp_chain))
            with open(key_path, "wb") as f:
                f.write(
                    self.cp_key.private_bytes(
                        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
                    )
                )
            context.load_cert_chain(cert_path, key_path)
        return context

    # ---- Certificates it trusts ----

    def trusted(self, certificate_type):
        return [c for t, c in self.roots if t == certificate_type]

    def install(self, certificate_type, text):
        """InstallCertificate: Accepted, Rejected or Failed."""
        try:
            cert = load_pem_chain(text)[0]
        except ValueError:
            return "Rejected"
        if cert.issuer != cert.subject or not _issued_by(cert, cert):
            return "Rejected"  # roots only
        if len(self.roots) >= MAX_CERTIFICATES:
            return "Failed"
        if not any(t == certificate_type and c == cert for t, c in self.roots):
            self.roots.append((certificate_type, cert))
        return "Accepted"

    def installed(self, types):
        """[(type, hash data, [child hash data])] of these types."""
        result = [(t, hash_data(c, c), []) for t, c in self.roots if t in types]
        if V2G_CHAIN in types and self.v2g_chain:
            chain = self.v2g_chain

            def issuer_of(i):
                if i + 1 < len(chain):
                    return chain[i + 1]
                return next((r for r in self.trusted(V2G_ROOT) if _issued_by(chain[i], r)), chain[i])

            children = [hash_data(chain[i], issuer_of(i)) for i in range(1, len(chain))]
            result.append((V2G_CHAIN, hash_data(chain[0], issuer_of(0)), children))
        return result

    def delete(self, data):
        """DeleteCertificate: Accepted, Failed or NotFound."""
        for entry in self.roots:
            certificate_type, cert = entry
            if same_hash_data(hash_data(cert, cert), data):
                if certificate_type == CS_ROOT and self.profile >= 2 and len(self.trusted(CS_ROOT)) == 1:
                    return "Failed"  # the connection depends on it
                self.roots.remove(entry)
                return "Accepted"
        return "NotFound"

    # ---- Its own certificates ----

    def request(self, kind):
        """A new key and the PEM CSR for it: CN the serial number, O the CpoName (A02.FR.13)."""
        key = ec.generate_private_key(ec.SECP256R1())
        self.pending[kind] = key
        attributes = [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "DE"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, self.config["CpoName"][0] or "Unknown"),
            x509.NameAttribute(NameOID.COMMON_NAME, self.options.serial),
        ]
        csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name(attributes)).sign(key, hashes.SHA256())
        return csr.public_bytes(serialization.Encoding.PEM).decode()

    def accept_chain(self, kind, text, root_type):
        """
        CertificateSigned: the chain must fit the key of our request and lead to a
        root we trust (A02.FR.06-08). Returns whether it was taken.
        """
        key = self.pending.get(kind)
        try:
            chain = load_pem_chain(text)
        except ValueError:
            return False
        now = datetime.now(timezone.utc)
        if key is None or _key_bits(chain[0].public_key()) != _key_bits(key.public_key()):
            return False
        if any(c.not_valid_after_utc < now or c.not_valid_before_utc > now for c in chain):
            return False
        if not all(_issued_by(c, issuer) for c, issuer in zip(chain, chain[1:])):
            return False
        if not any(_issued_by(chain[-1], root) for root in self.trusted(root_type)):
            return False
        del self.pending[kind]
        if kind == "ChargePointCertificate":
            self.cp_key, self.cp_chain = key, chain
        else:
            self.v2g_key, self.v2g_chain = key, chain
        logger.info(f"New {kind}, serial {format(chain[0].serial_number, 'x')}")
        return True

    @staticmethod
    def signing_certificate_ok(text):
        """SignedUpdateFirmware: a readable signing certificate, valid now."""
        try:
            cert = load_pem_chain(text)[0]
        except ValueError:
            return False
        now = datetime.now(timezone.utc)
        return cert.not_valid_before_utc <= now <= cert.not_valid_after_utc
