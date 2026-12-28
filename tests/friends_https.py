"""A loopback relay behind real TLS, so tests use the same HTTPS client as a real core. Nothing leaves this machine."""
from contextlib import contextmanager
import datetime
import ipaddress
import os
import ssl
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from rooms.friends import lab, relay


@contextmanager
def https_relay(folder, owner, name="relay"):
    """Yields the origin. The throwaway certificate is trusted through SSL_CERT_FILE only inside this block."""
    key = ec.generate_private_key(ec.SECP256R1())
    title = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agent-rooms test relay")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(title).issuer_name(title).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(relay.HOST))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    pem = folder / (name + ".pem")
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server = relay.server(relay.Queue(folder / (name + ".db")), registration=owner)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    with patch.dict(os.environ, SSL_CERT_FILE=str(pem)), lab.serving(server) as port:
        yield f"https://{relay.HOST}:{port}"
