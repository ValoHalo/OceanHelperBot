import html
import re
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

import httpx

_SOCIAL_PREVIEW_HOSTS = {"phixiv.net", "fixupx.com", "fxtwitter.com"}
_INTERSTITIAL_PATH_PREFIXES = (
    "/login",
    "/website-login",
    "/passport",
    "/signin",
    "/404",
    "/captcha",
    "/mp/wappoc_appmsgcaptcha",
)
_INTERSTITIAL_HOST_PREFIXES = ("login.", "passport.", "plogin.")
_REDIRECT_PARAM_NAMES = ("redirectPath", "redirect_uri", "redirect", "target_url", "returnUrl", "url")


def url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def is_social_preview_url(url: str) -> bool:
    hostname = url_host(url)
    return any(
        hostname == host or hostname.endswith(f".{host}")
        for host in _SOCIAL_PREVIEW_HOSTS
    )


def _decoded(value: str, rounds: int = 2) -> str:
    for _ in range(rounds):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return value


def _is_interstitial(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.lower()
    if any(host.startswith(prefix) for prefix in _INTERSTITIAL_HOST_PREFIXES):
        return True
    return any(path.startswith(prefix) for prefix in _INTERSTITIAL_PATH_PREFIXES)


def _unwrap_redirect_param(url: str, fallback_host: str) -> str | None:
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for key in _REDIRECT_PARAM_NAMES:
        raw = query.get(key)
        if not raw:
            continue
        candidate = _decoded(raw, rounds=2).strip()
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        elif candidate.startswith("/") and fallback_host:
            candidate = f"https://{fallback_host}{candidate}"
        if candidate.startswith(("http://", "https://")) and not _is_interstitial(candidate):
            return candidate
    return None


def _normalize_extracted_url(target: str, fallback_host: str) -> str:
    if target.startswith("//"):
        return "https:" + target
    if target.startswith("/") and fallback_host:
        return f"https://{fallback_host}{target}"
    return target


def strip_expanded_trailing_slash(url: str) -> str:
    parsed = urlsplit(url)
    if len(parsed.path) > 1 and parsed.path.endswith("/"):
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, parsed.fragment))
    return url


async def expand_short_url(
    url: str,
    client: httpx.AsyncClient,
    *,
    short_hosts: set[str] | frozenset[str],
    fallback_host: str = "",
    body_pattern: str | None = None,
) -> str | None:
    response = await client.get(url)
    visited = tuple(str(item.url) for item in (*response.history, response))
    content_type = response.headers.get("content-type", "").lower()
    raw_body = response.text[:750_000] if "text" in content_type or "html" in content_type else ""
    body = html.unescape(raw_body).replace("\\/", "/")

    # 1. Prefer the last visited URL that left the short-link domain and is not a login/error page.
    for candidate in reversed(visited):
        host = url_host(candidate)
        if not host or host in short_hosts:
            continue
        if not _is_interstitial(candidate):
            return strip_expanded_trailing_slash(candidate)

    # 2. If redirected to a login/interstitial page, try unwrapping its redirect query parameter.
    for candidate in reversed(visited):
        if _is_interstitial(candidate):
            unwrapped = _unwrap_redirect_param(candidate, fallback_host or url_host(candidate))
            if unwrapped and url_host(unwrapped) not in short_hosts:
                return strip_expanded_trailing_slash(unwrapped)

    # 3. Fallback: extract target URL from HTML/JS body using the rule's body_pattern.
    if body and body_pattern:
        compiled = re.compile(body_pattern, re.IGNORECASE)
        match = compiled.search(body) or compiled.search(_decoded(body))
        if match:
            target = _normalize_extracted_url(match.group(0), fallback_host)
            if target.startswith(("http://", "https://")) and url_host(target) not in short_hosts:
                return strip_expanded_trailing_slash(target)

    return None
