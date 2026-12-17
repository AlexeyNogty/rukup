import http.client
import ipaddress
import re
import socket
import ssl
from functools import lru_cache
from urllib.parse import urlsplit, urljoin


@lru_cache(maxsize=500)
def check_embeddable(url):
    try:
        for _ in range(4):
            u = urlsplit(url)
            if (
                u.scheme not in ("http", "https")
                or not u.hostname
                or u.username
                or u.password
            ):
                break
            port = u.port or (443 if u.scheme == "https" else 80)
            if port not in (80, 443, 8080, 8443):
                break
            addresses = socket.getaddrinfo(u.hostname, port, type=socket.SOCK_STREAM)
            if not addresses or any(
                not ipaddress.ip_address(a[4][0]).is_global for a in addresses
            ):
                break
            af, kind, proto, _, addr = addresses[0]
            raw = socket.socket(af, kind, proto)
            raw.settimeout(4)
            conn = http.client.HTTPConnection(u.hostname, port, timeout=4)
            try:
                raw.connect(addr)
                conn.sock = (
                    ssl.create_default_context().wrap_socket(
                        raw, server_hostname=u.hostname
                    )
                    if u.scheme == "https"
                    else raw
                )
                conn.request(
                    "GET",
                    (u.path or "/") + ("?" + u.query if u.query else ""),
                    headers={
                        "User-Agent": "Mozilla/5.0 (RukUP)",
                        "Accept": "text/html,*/*;q=0.5",
                    },
                )
                response = conn.getresponse()
                location = response.getheader("Location")
                if 300 <= response.status < 400 and location:
                    url = urljoin(url, location)
                    continue
                if re.search(
                    "deny|sameorigin", response.getheader("X-Frame-Options", ""), re.I
                ):
                    return {"embeddable": False, "reason": "X-Frame-Options"}
                csp = re.search(
                    r"frame-ancestors\s+([^;]+)",
                    response.getheader("Content-Security-Policy", ""),
                    re.I,
                )
                if csp and "*" not in csp[1].split():
                    return {"embeddable": False, "reason": "frame-ancestors"}
                return {"embeddable": True}
            finally:
                conn.close()
                raw.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return {"embeddable": True, "unknown": True}
