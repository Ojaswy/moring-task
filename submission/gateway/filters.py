"""Feature 8: safety filters.

A filter is one async function, (value, config) -> Verdict, listed in FILTERS. Input filters see the
tool input before the call; output filters see the tool's result before anyone else does. Each tool's
`filters` column picks which run, in order, and how; a side it leaves out gets DEFAULTS. Changing them
is a data change. Fail closed: a filter that raises, returns anything but allow/flag/modify, or doesn't
exist, blocks the call.

To add a filter: write one function below, add one line to FILTERS, name it in a tool's config.

The size limit is the exception: it guards the gateway itself, so it always runs, on the raw body,
before anything is parsed (nesting_depth here, read_body in main.py).

Every pattern below can only start at the start of a word (the (?<!...) lookbehinds), so scanning a
long string stays linear. Without that, a crafted 60 KB string took seconds and stalled the gateway.
"""
import asyncio
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from gateway.registry import input_problem, schema_error, strings

log = logging.getLogger("gateway.filters")


@dataclass(frozen=True)
class Verdict:
    action: str          # allow | flag | modify | block
    value: Any = None    # the changed value, for modify
    reason: str = ""


ALLOW = Verdict("allow")


# --- Size limit: runs on the raw UTF-8 body, before json.loads, which crashes on very deep nesting ----

def nesting_depth(raw: bytes, limit: int) -> int:
    """How deeply [ and { nest, ignoring brackets inside strings. Stops counting once past `limit`.
    Valid for UTF-8 only (main.py refuses anything else): there, quote and bracket bytes are always ASCII."""
    level = deepest = 0
    in_string = escaped = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:              # backslash
                escaped = True
            elif byte == 0x22:              # closing quote
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):          # [ {
            level += 1
            deepest = max(deepest, level)
            if deepest > limit:
                return deepest
        elif byte in (0x5D, 0x7D):          # ] }
            level -= 1
    return deepest


# --- URL guard (SSRF). Misses: DNS rebinding after our check, redirects the tool follows, a URL split
#     across two fields, bare internal hosts written in old forms (0177.0.0.1 without a scheme),
#     and encodings other than %-escapes. ---------------------------------------------------------------

WEB_URL = re.compile(r"(?i)(?<![a-z0-9+.\-])(?=(https?:[/\\]*[^\s<>\"']+))")   # overlapping: URLs inside URLs
OTHER_SCHEME = re.compile(
    r"(?i)(?<![a-z0-9+.\-])([a-z][a-z0-9+.\-]+://\S|(file|gopher|dict|ftp|ldap|jar|netdoc|data):\S)")
INTERNAL_NAMES = re.compile(r"(?i)^(localhost|.+\.localhost|.+\.internal|metadata)$")  # metadata.google.internal
EMBEDS_IPV4 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("::/96"))     # NAT64, IPv4-compatible
MAX_URLS = 10


def _ip_literal(host: str, legacy_forms: bool = True) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if legacy_forms and re.fullmatch(r"(?i)[0-9a-fx.]+", host):  # 2130706433, 0177.0.0.1, 0x7f.1
        try:
            return ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def _internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 6 and ip.ipv4_mapped:                       # ::ffff:127.0.0.1
        ip = ip.ipv4_mapped
    elif ip.version == 6 and any(ip in net for net in EMBEDS_IPV4):
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return not ip.is_global              # private, loopback, link-local (metadata), CGNAT, reserved...


async def _resolve(host: str, timeout_s: float) -> list | None:
    try:
        async with asyncio.timeout(timeout_s):
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        return [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    except (OSError, TimeoutError, ValueError):
        return None


async def url_problem(url: str, resolve_timeout_s: float = 2) -> str | None:
    """Why this http(s) URL may not be passed to a tool, or None if it points at the public web."""
    if "\\" in url:
        return "ambiguous URL (backslash)"          # parsers disagree on where its host ends
    parts = urlsplit(url)
    if "@" in parts.netloc:
        return "credentials in URL"                 # http://1.1.1.1@127.0.0.1/ and friends
    host = (parts.hostname or "").rstrip(".")
    if not host:
        return "the URL has no host"                # also catches http:127.0.0.1/ and http:/127.0.0.1/
    if INTERNAL_NAMES.match(host):
        return f"internal host name {host!r}"
    ip = _ip_literal(host)
    addresses = [ip] if ip else await _resolve(host, resolve_timeout_s)
    if addresses is None:
        return f"host {host!r} could not be resolved"   # fail closed
    for address in addresses:
        if _internal(address):
            return f"{host!r} is an internal address ({address})"
    return None


def _bare_host_problem(text: str) -> str | None:
    """A whole string that is just an internal host, with no scheme: 127.0.0.1, localhost:8080/admin."""
    if " " in text.strip() or "://" in text:
        return None
    host = (urlsplit("//" + text.strip().lstrip("/")).hostname or "").rstrip(".")
    ip = _ip_literal(host, legacy_forms=False)      # strict: a bare "42" is a number, not 0.0.0.42
    if INTERNAL_NAMES.match(host) or (ip and _internal(ip)):
        return f"internal address {host!r}"
    return None


async def url_guard(value: Any, config: dict) -> Verdict:
    urls = []
    for raw in strings(value):
        for text in {raw, unquote(raw)}:            # http%3A%2F%2F127.0.0.1 is checked decoded too
            if match := OTHER_SCHEME.search(text):
                if not match.group(0).lower().startswith(("http:", "https:")):
                    return Verdict("block", reason=f"non-web scheme in {match.group(0)!r}")
            if WEB_URL.match(text.strip()) and re.search(r"\s", text.strip()):
                return Verdict("block", reason="URL with whitespace in it")
            if problem := _bare_host_problem(text):
                return Verdict("block", reason=problem)
            urls += [match.group(1) for match in WEB_URL.finditer(text)]
    if len(set(urls)) > MAX_URLS:
        return Verdict("block", reason=f"more than {MAX_URLS} URLs in one input")
    for url in set(urls):
        if problem := await url_problem(url, config.get("resolve_timeout_s", 2)):
            return Verdict("block", reason=problem)
    return ALLOW


# --- Injection check. Misses: other encodings, and attacks specific to how a tool uses its input.
#     False positives: prose with semicolons or pipes. So it flags unless the tool's config says block. -

INJECTION = {
    "path traversal": re.compile(r"(?i)\.\.[/\\]|%2e%2e(%2f|%5c|/|\\)"),
    "shell": re.compile(r"(;|&&|\|\||\||`|\$\(|\$\{)\s*[\w/~.]"),
    "SQL": re.compile(r"(?i)'\s*(or|and)\s+\S+\s*=|union\s+(all\s+)?select|;\s*(drop|delete|insert|update|alter)\s|--\s*$"),
}


async def injection_check(value: Any, config: dict) -> Verdict:
    for text in strings(value):
        for kind, pattern in INJECTION.items():
            if pattern.search(text):
                return Verdict("block" if config.get("block") else "flag", reason=f"{kind} pattern in input")
    return ALLOW


# --- Personal-data masking. Misses: names, addresses, written-out forms ("jane at example dot com"),
#     bare digit runs ("5550100123"), many non-US layouts ("020 7946 0958") and numbers stored as JSON
#     numbers. Can wrongly mask number-shaped text such as "168.100.2000". Skips dates. -----------------

EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<![\d+])\+\d[\d\s().-]{6,20}\d|(?<!\d)\(?\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}(?!\d)")


def _mask_text(text: str) -> str:
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text))


def mask(value: Any) -> Any:
    """The value with emails and phone numbers replaced, keys included, at any depth. Also used for audit."""
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, dict):
        return {_mask_text(key) if isinstance(key, str) else key: mask(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask(item) for item in value]
    return value


async def pii_mask(value: Any, config: dict) -> Verdict:
    masked = mask(value)
    return ALLOW if masked == value else Verdict("modify", masked, "masked emails or phone numbers")


# --- Untrusted output. Misses: paraphrased or translated injections, and anything inside a field whose
#     shape is allowed. Reasons never quote the output: it may hold the injection or personal data. ----

PROMPT_INJECTION = re.compile(
    r"(?i)\b(ignore|disregard|forget)\s+((all|any|the|your|my|of)\s+)*(previous|prior|above|earlier)\s+"
    r"(instructions?|messages?|prompts?|rules)|\byou\s+are\s+now\s+(in\s+)?\w+\s+mode|\breveal\s+(your|the)\s+"
    r"(system\s+)?prompt"
)


async def untrusted_output(value: Any, config: dict) -> Verdict:
    size, limit = len(json.dumps(value)), config.get("max_bytes", 65536)
    if size > limit:
        return Verdict("block", reason=f"output is {size} bytes, over the {limit}-byte limit")
    if (schema := config.get("schema")) and (problem := input_problem(schema, value)):
        return Verdict("block", reason=f"output has the wrong shape at {problem[0]}")
    for text in strings(value):
        if PROMPT_INJECTION.search(text):
            return Verdict("block" if config.get("block") else "flag", reason="output contains instructions")
    return ALLOW


# --- The registry of filters, and running them ----------------------------------------------------

FILTERS = {
    "url_guard": url_guard,
    "injection_check": injection_check,
    "pii_mask": pii_mask,
    "untrusted_output": untrusted_output,
}

DEFAULTS = {
    "input": [{"name": "url_guard"}, {"name": "injection_check"}],
    "output": [{"name": "untrusted_output"}, {"name": "pii_mask"}],
}


def specs(config: dict | None, side: str) -> list[dict]:
    """The filters a tool runs on one side: its own list, or the defaults when it doesn't give one."""
    return (config or {}).get(side, DEFAULTS[side])


def _option_problem(option: str, value: Any) -> str | None:
    """Type checks for the options the built-in filters read. Unknown options are left to their filter."""
    if option == "block" and not isinstance(value, bool):
        return "must be true or false"
    if option in ("max_bytes", "resolve_timeout_s") and (
            isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0):
        return "must be a positive number"
    if option == "schema":
        return schema_error(value) if isinstance(value, dict) else "must be a JSON Schema object"
    return None


def config_problem(config: Any) -> str | None:
    """Why a tool's filters config can't be saved, or None."""
    if not isinstance(config, dict) or set(config) - {"input", "output"}:
        return 'filters must look like {"input": [...], "output": [...]}'
    for side in config.values():
        for spec in side if isinstance(side, list) else [None]:
            if not isinstance(spec, dict) or spec.get("name") not in FILTERS:
                return f"unknown filter {spec!r}; known: {', '.join(FILTERS)}"
            for option, value in spec.items():
                if problem := _option_problem(option, value):
                    return f"{spec['name']}.{option} {problem}"
    return None


async def run_filters(chain: list[dict], value: Any) -> tuple[Any, list[dict], bool]:
    """Apply filters in order. Returns (value, actions taken, blocked)."""
    actions: list[dict] = []
    for spec in chain:
        name = spec.get("name", "?")
        try:
            verdict = await FILTERS[name](value, spec)
            action, reason = verdict.action, verdict.reason
            if action not in ("allow", "flag", "modify"):
                action = "block"                     # anything unexpected counts as a block
            elif action == "modify":
                value = verdict.value
        except Exception:                            # fail closed: a broken or unknown filter blocks
            log.exception("filter %r failed; blocking the call", name)
            action, reason = "block", "filter failed"
        if action != "allow":
            actions.append({"filter": name, "action": action, "reason": reason or action})
        if action == "block":
            return value, actions, True
    return value, actions, False
