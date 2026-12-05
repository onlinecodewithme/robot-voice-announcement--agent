"""Interop fixes applied to aiortc at import time.

aiortc's DTLS context offers only ECDHE-ECDSA cipher suites. That works with
browsers and Google libwebrtc (which use ECDSA certificates) but fails against
peers with RSA certificates, such as GStreamer webrtcbin: the handshake dies at
once with OpenSSL "no shared cipher" (0A0000C1). Appending the ECDHE-RSA suites
lets both kinds of peer connect; ECDSA suites stay first, so nothing changes
for clients that already worked.
"""

from aiortc import rtcdtlstransport

_CIPHERS = b":".join([
    b"ECDHE-ECDSA-AES128-GCM-SHA256",
    b"ECDHE-ECDSA-CHACHA20-POLY1305",
    b"ECDHE-ECDSA-AES128-SHA",
    b"ECDHE-ECDSA-AES256-SHA",
    b"ECDHE-RSA-AES128-GCM-SHA256",
    b"ECDHE-RSA-AES256-GCM-SHA384",
    b"ECDHE-RSA-CHACHA20-POLY1305",
    b"ECDHE-RSA-AES128-SHA",
    b"ECDHE-RSA-AES256-SHA",
])


def apply() -> None:
    cls = rtcdtlstransport.RTCCertificate
    if getattr(cls, "_announce_patched", False):
        return
    original = cls._create_ssl_context

    def _create_ssl_context(self, srtp_profiles):
        ctx = original(self, srtp_profiles)
        ctx.set_cipher_list(_CIPHERS)
        return ctx

    cls._create_ssl_context = _create_ssl_context
    cls._announce_patched = True
