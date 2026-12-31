"""Which PCs this one is paired with, and the certificates they prove it with.

Pairing follows ORRERY's Peer Mail: each PC makes one self-signed
certificate, and the two exchange only the public halves as a one-line
code. Every connection then shows a certificate on both ends (mutual TLS),
and the certificate's SHA-256 fingerprint says which PC it is. A person
compares the fingerprints when joining, so a swapped code is noticed.

Under the state folder:

    peers.json             this PC's name and address, and the paired PCs
    peer-tls/identity.pem  this PC's private key and certificate; stays here

``python hub/cli.py peer`` edits them; the running host notices the change
(host/peer_link.py). cryptography is imported only where it is needed, so a
host that is not paired runs without it.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from host.programs import state_dir
from hub.db import HubError, check_peer

PORT = 8792
VALID_DAYS = 365
RENEW_DAYS = 30          # Warn, and let ``pair`` make a new certificate, this long before the end.
CODE_PREFIX = "orrery-win-peer1:"
MAX_CODE = 8192
# What a paired PC may do here: write mail, or also see and operate the agents.
MAIL, FULL = "mail", "full"


class PeerError(ValueError):
    """A pairing problem; the message is safe to show a person."""


@dataclass
class Peer:
    ip: str
    port: int
    cert: str            # PEM
    sha256: str
    expires: str
    access: str = MAIL


@dataclass
class Config:
    label: str
    ip: str
    port: int
    sha256: str
    expires: str
    peers: dict[str, Peer] = field(default_factory=dict)

    def label_of(self, sha256: str) -> str | None:
        return next((label for label, peer in self.peers.items() if peer.sha256 == sha256), None)


def config_path() -> Path:
    return state_dir() / "peers.json"


def identity_path() -> Path:
    return state_dir() / "peer-tls" / "identity.pem"


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        for attempt in range(20):
            try:
                os.replace(name, path)
                return
            except PermissionError:  # The host is reading the old file at this moment.
                if attempt == 19:
                    raise
                time.sleep(0.05)
    except BaseException:  # It may hold the private key: leave nothing behind.
        Path(name).unlink(missing_ok=True)
        raise


def check_ip(value: object) -> str:
    try:
        ip = ipaddress.ip_address(str(value).strip().strip("[]"))
    except ValueError as exc:
        raise PeerError(f"{value!r} is not an IP address") from exc
    if ip.is_unspecified or ip.is_multicast:
        raise PeerError(f"{ip} cannot be used: name one address of this PC")
    return str(ip)


def check_port(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise PeerError("the port must be 1-65535")
    return value


def base_url(ip: str, port: int) -> str:
    return f"https://[{ip}]:{port}" if ":" in ip else f"https://{ip}:{port}"


def load(path: Path | None = None) -> Config | None:
    """The configuration, or None when this PC was never set up for pairing.

    Raises OSError when it cannot be read just now, PeerError when it is broken.
    """
    try:
        data = json.loads((path or config_path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise PeerError(f"peers.json is not valid JSON: {exc}") from exc
    try:
        config = Config(check_peer(data["label"]), check_ip(data["ip"]), check_port(data["port"]),
                        str(data["sha256"]), str(data["expires"]))
        for label, row in data["peers"].items():
            cert = str(row["cert"])
            # Derived, not trusted from the file: the pin must be of this very certificate.
            config.peers[check_peer(label)] = Peer(
                check_ip(row["ip"]), check_port(row["port"]), cert,
                fingerprint(ssl.PEM_cert_to_DER_cert(cert)), str(row["expires"]),
                FULL if row.get("access") == FULL else MAIL)  # Anything unclear is the lesser one.
        for expires in (config.expires, *(peer.expires for peer in config.peers.values())):
            days_left(expires)  # Raises unless it is a time with a time zone.
    except PeerError:
        raise
    except (KeyError, TypeError, AttributeError, HubError, ValueError) as exc:
        raise PeerError(f"peers.json is broken: {exc!r}") from exc
    return config


def save(config: Config) -> None:
    write_atomic(config_path(), json.dumps(asdict(config), indent=2).encode("utf-8"))


# Certificates ---------------------------------------------------------------

def fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def short(sha256: str) -> str:
    """The first 128 bits, grouped for comparing by eye."""
    return "-".join(sha256[i:i + 4] for i in range(0, 32, 4))


def make_identity(ip: str, *, days: float = VALID_DAYS, path: Path | None = None) -> tuple[str, str]:
    """Write a new key and certificate for ``ip``; returns its fingerprint and end date."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "orrery-peer")])
    start = datetime.now(timezone.utc).replace(microsecond=0)
    end = start + timedelta(days=days)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        # The other PC's clock may be behind.
        .not_valid_before(min(start, end) - timedelta(days=1)).not_valid_after(end)
        # Not a CA: trusting this certificate trusts nothing it could sign.
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH,
                                              ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(key, hashes.SHA256()))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    # One file, so that key and certificate are never replaced one without the other.
    write_atomic(path or identity_path(), pem + cert.public_bytes(serialization.Encoding.PEM))
    return fingerprint(cert.public_bytes(serialization.Encoding.DER)), end.isoformat()


def own_certificate() -> bytes:
    """This PC's certificate (DER), without the key beside it."""
    try:
        text = identity_path().read_text(encoding="ascii")
        return ssl.PEM_cert_to_DER_cert(text[text.index("-----BEGIN CERTIFICATE-----"):])
    except (OSError, ValueError) as exc:
        raise PeerError(f"this PC's certificate cannot be read ({exc}): run 'peer pair --renew'") from exc


def days_left(expires: str) -> float:
    return (datetime.fromisoformat(expires) - datetime.now(timezone.utc)).total_seconds() / 86400


class _PinnedObject(ssl.SSLObject):
    """Ends the handshake unless the other side's certificate is one we paired with."""

    def do_handshake(self):
        super().do_handshake()
        der = self.getpeercert(True)
        if not der or fingerprint(der) not in self.context.pins:
            raise ssl.SSLCertVerificationError("the certificate is not the paired one")


class _PinnedContext(ssl.SSLContext):
    sslobject_class = _PinnedObject
    pins: frozenset[str] = frozenset()


def tls_context(peers: list[Peer], *, server: bool, identity: Path | None = None) -> ssl.SSLContext:
    """Mutual TLS that trusts exactly the certificates of ``peers``."""
    context = _PinnedContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED  # A client context also checks the IP address.
    context.load_cert_chain(identity or identity_path())
    for peer in peers:
        context.load_verify_locations(cadata=peer.cert)
    # All these certificates carry the same name, by which OpenSSL looks for an issuer:
    # with several PCs it would check one's signature with the key of another. This
    # flag makes it accept a certificate that is itself in the list. The pins still decide.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.pins = frozenset(peer.sha256 for peer in peers)
    return context


# Pairing --------------------------------------------------------------------

def default_label() -> str:
    label = re.sub(r"[^a-z0-9]+", "-", socket.gethostname().lower()).strip("-")[:63].strip("-")
    if not label:
        raise PeerError("this PC's name has no usable letters: choose one with --label")
    return label


def check_local(ip: str) -> None:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    with socket.socket(family) as probe:
        try:
            probe.bind((ip, 0))
        except OSError as exc:
            raise PeerError(f"{ip} is not an address of this PC right now") from exc


def pair(label: str | None = None, ip: str | None = None, port: int | None = None, *,
         renew: bool = False, tailscale=None) -> tuple[Config, bool]:
    """Set this PC up for pairing, or change it; True when the certificate is new.

    ``tailscale`` returns this PC's Tailscale address, for when none was ever given.
    """
    old = load()
    label = check_peer(label or (old.label if old else default_label()))
    if ip is None:
        ip = old.ip if old else tailscale() if tailscale else None
        if not ip:
            raise PeerError("give this PC's address with --ip (Tailscale is not running)")
    ip = check_ip(ip)
    port = check_port(port if port is not None else old.port if old else PORT)
    check_local(ip)
    if old and label in old.peers:
        raise PeerError(f"a paired PC is already called {label}")
    new = (renew or old is None or old.ip != ip or days_left(old.expires) < RENEW_DAYS
           or not identity_path().is_file())
    sha256, expires = make_identity(ip) if new else (old.sha256, old.expires)
    config = Config(label, ip, port, sha256, expires, old.peers if old else {})
    save(config)
    return config, new


def encode(config: Config) -> str:
    data = dict(label=config.label, ip=config.ip, port=config.port,
                cert=base64.b64encode(own_certificate()).decode("ascii"))
    raw = json.dumps(data, separators=(",", ":")).encode("ascii")
    return CODE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode(code: str) -> tuple[str, Peer]:
    from cryptography import x509

    code = "".join(code.split())  # A terminal may have wrapped the line.
    if not code.startswith(CODE_PREFIX) or len(code) > MAX_CODE:
        raise PeerError(f"this is not a pairing code (it starts with {CODE_PREFIX})")
    raw = code[len(CODE_PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        label, ip, port = check_peer(data["label"]), check_ip(data["ip"]), check_port(data["port"])
        der = base64.b64decode(data["cert"], validate=True)
        cert = x509.load_der_x509_certificate(der)
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        addresses = names.get_values_for_type(x509.IPAddress)
    except (binascii.Error, KeyError, TypeError, ValueError, x509.ExtensionNotFound) as exc:
        raise PeerError("the pairing code is damaged; copy the whole line again") from exc
    if ipaddress.ip_address(ip) not in addresses:
        raise PeerError("the pairing code's certificate is for another address")
    return label, Peer(ip, port, ssl.DER_cert_to_PEM_cert(der), fingerprint(der),
                       cert.not_valid_after_utc.isoformat())


def check_join(label: str, peer: Peer) -> Config:
    """The configuration, if that PC can be registered in it; PeerError if not."""
    config = load()
    if config is None:
        raise PeerError("run 'peer pair' on this PC first")
    if peer.sha256 == config.sha256 or label == config.label:
        raise PeerError("this is this PC's own code, or the other PC has the same name")
    if days_left(peer.expires) <= 0:
        raise PeerError("the code's certificate has expired; run 'peer pair' on the other PC again")
    return config


def join(label: str, peer: Peer, *, confirmed: bool = False) -> list[str]:
    """Register a PC; returns the older names of the same PC, which are dropped.

    It keeps the access it had. A new certificate inherits full access only
    when a person ``confirmed`` that it is the same PC.
    """
    config = check_join(label, peer)
    renamed = [old for old, known in config.peers.items() if known.sha256 == peer.sha256 and old != label]
    peer.access = access_after_join(config, label, peer, confirmed)
    for old in renamed:
        del config.peers[old]
    config.peers[label] = peer
    save(config)
    return renamed


def access_after_join(config: Config, label: str, peer: Peer, confirmed: bool) -> str:
    """The access a PC has once it is joined, from the entries it replaces."""
    replaced = [known for name, known in config.peers.items() if name == label or known.sha256 == peer.sha256]
    keeps = replaced and all(known.access == FULL and (confirmed or known.sha256 == peer.sha256)
                             for known in replaced)
    return FULL if keeps else MAIL


def set_access(label: str, access: str) -> None:
    if access not in (MAIL, FULL):
        raise PeerError(f"access is {MAIL} or {FULL}, not {access}")
    config = load()
    if config is None or label not in config.peers:
        raise PeerError(f"{label} is not paired with this PC")
    config.peers[label].access = access
    save(config)


def remove(label: str) -> None:
    config = load()
    if config is None or label not in config.peers:
        raise PeerError(f"{label} is not paired with this PC")
    del config.peers[label]
    save(config)
