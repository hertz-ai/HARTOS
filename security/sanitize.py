"""
Input Sanitization & Validation
Prevents SQL LIKE injection, path traversal, XSS, and input abuse.
"""

import ipaddress
import re
import os
import html
import logging
import unicodedata
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

logger = logging.getLogger('hevolve_security')


def escape_like(value: str) -> str:
    """
    Escape SQL LIKE wildcards to prevent LIKE injection.
    Users searching for '%' would otherwise match everything.
    """
    return (
        value
        .replace('\\', '\\\\')
        .replace('%', '\\%')
        .replace('_', '\\_')
    )


def sanitize_path(user_input: str, base_dir: str) -> str:
    """
    Validate a file path stays within base_dir.
    Raises ValueError on path traversal attempt.

    Usage:
        safe_path = sanitize_path(f"{prompt_id}.json", "prompts")
    """
    base = Path(base_dir).resolve()
    # Strip any path separators from the input
    cleaned = user_input.replace('..', '').replace('/', '').replace('\\', '')
    target = (base / cleaned).resolve()

    if not str(target).startswith(str(base)):
        logger.warning(f"Path traversal blocked: {user_input!r} escapes {base_dir}")
        raise ValueError(f"Invalid path: {user_input}")

    return str(target)


def sanitize_html(text: str) -> str:
    """
    Escape HTML entities to prevent stored XSS.
    Apply to all user-generated text before JSON serialization.
    """
    if not isinstance(text, str):
        return text
    return html.escape(text, quote=True)


def validate_input(
    value: str,
    max_length: int = 10000,
    min_length: int = 0,
    pattern: Optional[str] = None,
    field_name: str = 'input',
) -> str:
    """
    Validate input string against length and pattern constraints.
    Raises ValueError with descriptive message on failure.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    value = value.strip()

    if len(value) < min_length:
        raise ValueError(f"{field_name} must be at least {min_length} characters")

    if len(value) > max_length:
        raise ValueError(f"{field_name} exceeds maximum length of {max_length}")

    if pattern and not re.match(pattern, value):
        raise ValueError(f"{field_name} contains invalid characters")

    return value


def validate_prompt_id(prompt_id) -> str:
    """Validate prompt_id is a safe integer string."""
    pid = str(prompt_id).strip()
    if not re.match(r'^\d+$', pid):
        raise ValueError(f"Invalid prompt_id: must be numeric, got {pid!r}")
    return pid


def validate_user_id(user_id) -> str:
    """Validate user_id is alphanumeric."""
    uid = str(user_id).strip()
    if not re.match(r'^[a-zA-Z0-9_-]+$', uid):
        raise ValueError(f"Invalid user_id: must be alphanumeric, got {uid!r}")
    return uid


def validate_username(username: str) -> str:
    """Validate username format for social platform."""
    return validate_input(
        username,
        max_length=50,
        min_length=2,
        pattern=r'^[a-zA-Z0-9_.@-]+$',
        field_name='username',
    )


def validate_password(password: str) -> str:
    """Validate password meets minimum requirements."""
    return validate_input(
        password,
        max_length=128,
        min_length=8,
        field_name='password',
    )


def validate_search_query(query: str) -> str:
    """Validate and sanitize search query."""
    return validate_input(
        query,
        max_length=200,
        min_length=1,
        field_name='search query',
    )


def validate_post_content(content: str) -> str:
    """Validate post content length."""
    return validate_input(
        content,
        max_length=40000,
        min_length=1,
        field_name='post content',
    )


def validate_comment(content: str) -> str:
    """Validate comment content length."""
    return validate_input(
        content,
        max_length=10000,
        min_length=1,
        field_name='comment',
    )


#: Cloud metadata endpoints: AWS/GCP/Azure (169.254.169.254), AWS over IPv6
#: (fd00:ec2::254), Alibaba (100.100.100.200), and GCP's names.
_METADATA_HOSTS = frozenset({'169.254.169.254', 'fd00:ec2::254',
                             '100.100.100.200', 'metadata.google.internal',
                             'metadata.internal'})
#: validate_url's refusal of a metadata address.  Callers that word their
#: own advice for it compare against this, not a word in the text.
METADATA_REFUSAL = "Access to cloud metadata endpoint blocked"


def _ipv4_part(text: str):
    """One part of an IPv4 host as a browser reads it (WHATWG URL): 0x/0X
    hex, a leading 0 octal, else decimal; None when it is not a number."""
    try:
        if text[:2] in ('0x', '0X'):
            return int(text[2:] or '0', 16)
        if len(text) > 1 and text.startswith('0'):
            return int(text[1:], 8)
        return int(text, 10)
    except ValueError:
        return None


def _host_address(hostname: str):
    """The IP address ``hostname`` names, the way a browser reads it, or
    None for a domain name: IPv6 (an IPv4-mapped one gives its IPv4), and
    IPv4 in 1 to 4 dot-separated parts, each decimal, hex or octal, the last
    part filling the bytes that remain (2852039166 and 169.254.43518 are
    both 169.254.169.254)."""
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        addr = None
    if addr is not None:
        mapped = getattr(addr, 'ipv4_mapped', None)
        return mapped if mapped is not None else addr
    parts = hostname.split('.')
    if not 1 <= len(parts) <= 4 or not all(parts):
        return None
    numbers = [_ipv4_part(p) for p in parts]
    if any(n is None for n in numbers):
        return None
    *head, last = numbers
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(numbers)):
        return None
    value = last
    for i, n in enumerate(head):
        value += n << (8 * (3 - i))
    return ipaddress.IPv4Address(value)


def url_host(url: str) -> str:
    """The host a browser reaches for ``url``, as it maps it (UTS46),
    lower case, '' when it has none.  Every check of a URL's host reads
    this, never urlparse(url).hostname.  (requests refuses some of these
    spellings outright; the check is for the reader that does not.)

    A browser and requests read an address differently from urlparse:
    "\\" is "/" in an http(s) address (so http://169.254.169.254\\@example.com/
    goes to 169.254.169.254, not example.com), the host is percent-decoded
    (%31%36%39 is 169), full-width and ideographic dots are dots, and an
    IPv6 zone id names no other host.  A trailing dot names the same host.
    rv_br4 on 10e461072 measured requests reaching 169.254.169.254 through
    the first two while the check read another host."""
    try:
        hostname = urlparse(str(url or '').strip().replace('\\', '/')).hostname
    except ValueError:
        return ''
    host = unicodedata.normalize('NFKC', unquote(hostname or ''))
    if ':' in host:
        host = host.split('%', 1)[0]         # IPv6 zone id: fe80::1%eth0
    # The browser maps a host through UTS46 before it reads it: some
    # characters are dropped (a soft hyphen, zero-width space, variation
    # selector), so http://169.254.169.254<soft hyphen>/ is the metadata
    # address to Chrome (rv_br5 on 9103f437a, measured with Chrome's own
    # parser).  idna is requests' own dependency; without it, the format
    # characters are dropped by hand (_ignored_in_host).  Neither case is
    # silent (rv_br5 on 9454f9cb9: a bare `except Exception: pass` hid a
    # missing idna, and then U+180B reached the metadata address).
    try:
        import idna
        host = idna.uts46_remap(host, std3_rules=False, transitional=False)
    except ImportError:
        logger.warning("url_host: idna is not installed; a host is mapped by "
                       "the hand rule only (_ignored_in_host)")
    except idna.IDNAError as e:
        # A host UTS46 refuses (a private-use or control character) is one
        # the browser refuses too (rv_br5 measured Chrome on each); the hand
        # rule below still drops what it drops.
        logger.debug(f"url_host: UTS46 refused {host!r}: {e}")
    host = ''.join(ch for ch in host if not _ignored_in_host(ch))
    host = host.replace('。', '.')       # NFKC leaves the ideographic stop
    return host.rstrip('.').lower()


def _ignored_in_host(ch: str) -> bool:
    """A character a browser drops from a host: a format character (soft
    hyphen, zero-width space and joiners, word joiner, byte-order mark),
    a variation selector, a Mongolian free variation selector or vowel
    separator (U+180B-U+180F: Chrome drops U+180B, measured by rv_br5 on
    9454f9cb9), or the combining grapheme joiner."""
    code = ord(ch)
    return (unicodedata.category(ch) == 'Cf' or 0xFE00 <= code <= 0xFE0F
            or 0xE0100 <= code <= 0xE01EF or 0x180B <= code <= 0x180F
            or code == 0x034F)


def validate_url(url: str, allow_private: bool = True) -> str:
    """Validate URL is safe for server-side requests (SSRF protection).

    Always blocks what is never a legitimate target: non-http(s) schemes and
    cloud metadata endpoints. Private, LAN and loopback addresses are allowed
    by default -- owner, 2026-09-14: "Allow shd be default on everywhere, no
    unnecessarily redirecting in the name of security". A node serves its own
    uploads on localhost and reads from the user's LAN, and refusing those
    refused the user, not an attacker. A caller that must refuse them passes
    allow_private=False.

    Raises ValueError on unsafe URLs.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")

    parsed = urlparse(url.strip())

    # Scheme check
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f"URL scheme must be http or https, got {parsed.scheme!r}")

    hostname = url_host(url)
    if not hostname:
        raise ValueError("URL must have a hostname")

    # The address a browser would reach (url_host, then _host_address):
    # 169.254.169.254 also arrives as 2852039166, 0xa9fea9fe,
    # 0251.0376.0251.0376, 169.254.43518, ::ffff:169.254.169.254,
    # %31%36%39.254.169.254 or before a "\", and a trailing dot names the
    # same host (rv_br3 on 506273cc7: Chrome opened http://2130706433:<p>/
    # as 127.0.0.1, and every such spelling passed a plain string compare;
    # rv_br4 on 10e461072: requests reached it percent-encoded and through
    # "\").
    addr = _host_address(hostname)

    # Block cloud metadata endpoints
    if hostname in _METADATA_HOSTS or (addr is not None
                                       and str(addr) in _METADATA_HOSTS):
        raise ValueError(METADATA_REFUSAL)

    # Block private/reserved IPs (unless explicitly allowed for internal tools)
    if not allow_private:
        if addr is not None:
            if addr.is_private or addr.is_reserved or addr.is_loopback or addr.is_link_local:
                raise ValueError(f"URL targets private/reserved IP: {hostname}")

        # Block localhost variants
        if hostname.lower() in ('localhost', '0.0.0.0', '127.0.0.1', '::1'):
            raise ValueError("URL targets localhost")

    return url.strip()
