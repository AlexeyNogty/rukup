import ipaddress
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

root = Path(__file__).parent / "certs"
root.mkdir(exist_ok=True)
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "RukUP development")])
addresses = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
try:
    addresses.update(
        ipaddress.ip_address(info[4][0].split("%")[0])
        for info in socket.getaddrinfo(socket.gethostname(), None)
        if info[4][0]
    )
except OSError:
    pass
names = [
    x509.DNSName("localhost"),
    *(x509.IPAddress(ip) for ip in sorted(addresses, key=str)),
]
now = datetime.now(timezone.utc)
cert = (
    x509.CertificateBuilder()
    .subject_name(subject)
    .issuer_name(subject)
    .public_key(key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - timedelta(minutes=5))
    .not_valid_after(now + timedelta(days=365))
    .add_extension(x509.SubjectAlternativeName(names), critical=False)
    .sign(key, hashes.SHA256())
)
(root / "key.pem").write_bytes(
    key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
)
(root / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
print("Certificate created in certs/.")
