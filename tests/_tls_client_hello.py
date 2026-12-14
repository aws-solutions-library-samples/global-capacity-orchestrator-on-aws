"""What a TLS client context offers on the wire, read from its ClientHello.

The reader is ``client_hello`` in ``.github/scripts/check_tls_key_exchange.py``,
the check CI runs inside the Lambda Python base image and a service image.
Loading it here lets the tests of GCO's own client contexts (the proxy
Lambdas' ``backend_tls``, the services' ``internal_tls``, the Mooncake PD
proxy) assert what those contexts send: TLS 1.3 only, and the groups they
send a key share for.
"""

from __future__ import annotations

import importlib.util
import ssl
import sys
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "check_tls_key_exchange.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_tls_key_exchange", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_tls_key_exchange = _load()
client_hello = check_tls_key_exchange.client_hello
TLS_1_2: int = check_tls_key_exchange.TLS_1_2
TLS_1_3: int = check_tls_key_exchange.TLS_1_3
X25519MLKEM768: int = check_tls_key_exchange.X25519MLKEM768
#: IANA TLS Supported Groups numbers the tests name.
X25519 = 0x001D
SECP384R1 = 0x0018

#: OpenSSL has the ML-KEM hybrid groups from 3.5. The Lambda Python runtime
#: and the service images are held to it by the CI jobs that run the check
#: inside those images; a developer's interpreter may be older.
OPENSSL_HAS_ML_KEM = ssl.OPENSSL_VERSION_INFO >= (3, 5)
