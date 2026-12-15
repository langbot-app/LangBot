import base64
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def cipher(ap, workspace, purpose=b'services.search'):
    secret = ap.instance_config.data['system']['jwt']['secret'].encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=workspace.encode(), info=purpose).derive(secret)
    return Fernet(base64.urlsafe_b64encode(key))
