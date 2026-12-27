"""Encrypt a value so that only the Sealed Secrets controller in the cluster can read it.

Same format as `kubeseal` with strict scope: the value works only for the given Secret in the given
namespace, so it is safe in Git.
"""

import base64
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def seal(value: str, certificate: bytes, namespace: str, name: str) -> str:
    key = os.urandom(32)
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                        label=f"{namespace}/{name}".encode())
    sealed_key = x509.load_pem_x509_certificate(certificate).public_key().encrypt(key, oaep)
    # The key is used once, so the fixed nonce that this format prescribes is safe.
    sealed_value = AESGCM(key).encrypt(bytes(12), value.encode(), None)
    return base64.b64encode(len(sealed_key).to_bytes(2, "big") + sealed_key + sealed_value).decode()
