import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from ocean_helper_bot.features.link_cleaner.processors import (
    expand_short_url,
    is_social_preview_url,
    url_host,
)
from ocean_helper_bot.features.link_cleaner.rules import (
    DEFAULT_RULES,
    LinkRule,
    RuleStore,
    apply_rewrites,
    apply_rule,
    clean_tracking_params,
)

LOGGER = logging.getLogger(__name__)
MAX_PIPELINE_HOPS = 4


def _needs_http(url: str, rule: LinkRule | None) -> bool:
    return rule is not None and rule.enabled and url_host(url) in rule.expand_hosts


def _merge_source_params(candidate: str, original: list[tuple[str, str]]) -> str:
    parsed = urlsplit(candidate)
    groups: dict[str, list[tuple[str, str]]] = {}
    for name, value in original:
        groups.setdefault(name, []).append((name, value))
    previous = parse_qsl(parsed.query, keep_blank_values=True)
    # Explicit parameters on the shared short URL override redirect defaults.
    merged: list[tuple[str, str]] = []
    used: set[str] = set()
    for name, value in previous:
        if name not in groups:
            merged.append((name, value))
        elif name not in used:
            merged.extend(groups[name])
            used.add(name)
    merged.extend((name, value) for name, value in original if name not in used)
    if merged == previous:
        return candidate
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(merged), parsed.fragment))


async def transform_url(
    url: str,
    rule: LinkRule,
    client: httpx.AsyncClient | None,
    *,
    by_host: dict[str, LinkRule] | None = None,
) -> str:
    if not rule.enabled:
        return url

    # Stage 1: Short-link resolution (if the incoming host is a configured short-link host).
    was_expanded = False
    full_url = url
    active_rule = rule
    if url_host(url) in rule.expand_hosts:
        if client is None:
            raise ValueError("短链解析失败，请更换链接后重试。")
        expanded = await expand_short_url(
            url,
            client,
            short_hosts=set(rule.expand_hosts),
            fallback_host=rule.host,
            body_pattern=rule.body_pattern,
        )
        if expanded is None:
            raise ValueError("短链解析失败，请更换链接后重试。")

        resolved_host = url_host(expanded)
        target_rule = (by_host or {}).get(resolved_host)
        if resolved_host in rule.hosts:
            active_rule = rule
        elif target_rule is not None:
            active_rule = target_rule
        else:
            # Expanded to an unconfigured host (e.g., activity/invite H5 page like pages-fast.m.taobao.com
            # or pro.m.jd.com): leave the original short link untouched to avoid breaking invites/coupons.
            return url

        if not active_rule.enabled:
            return url

        original_allowed = [
            (name, value)
            for name, value in parse_qsl(urlsplit(url).query, keep_blank_values=True)
            if active_rule.allows(name, value)
        ]
        if original_allowed:
            expanded = _merge_source_params(expanded, original_allowed)
        full_url = expanded
        was_expanded = True

    # Stage 2: Declarative rule pattern engine (rewrites -> path check -> replacement + param cleaning).
    current_url = full_url
    current_rule = active_rule
    visited_urls = {url, full_url}

    for _ in range(MAX_PIPELINE_HOPS):
        if not current_rule.enabled:
            return url if was_expanded else current_url

        rewritten = apply_rewrites(current_url, current_rule)
        if was_expanded and current_rule.path_pattern and not current_rule.matches_path(urlsplit(rewritten).path):
            # Expanded URL landed on a non-target path (e.g., activity/lottery page): keep original short link.
            return url

        transformed = apply_rule(current_url, current_rule)
        next_host = url_host(transformed)
        if next_host not in current_rule.hosts and by_host and next_host in by_host:
            next_rule = by_host[next_host]
            if next_rule.host != current_rule.host and transformed not in visited_urls:
                visited_urls.add(transformed)
                current_url = transformed
                current_rule = next_rule
                continue
        return transformed

    return current_url


def link_client(proxy_url: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True,
        max_redirects=10,
        timeout=httpx.Timeout(15.0, connect=10.0),
        proxy=proxy_url,
        headers={"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36"},
    )


async def preview_rule(rule: LinkRule, proxy_url: str | None = None) -> str:
    if _needs_http(rule.sample_url, rule):
        async with link_client(proxy_url) as client:
            return await transform_url(rule.sample_url, rule, client)
    return await transform_url(rule.sample_url, rule, None)


async def _clean_one(
    url: str,
    rule: LinkRule | None,
    client: httpx.AsyncClient | None,
    by_host: dict[str, LinkRule],
) -> str | None:
    try:
        if rule is not None:
            return await transform_url(url, rule, client, by_host=by_host)
        return clean_tracking_params(url)
    except (httpx.HTTPError, ValueError):
        LOGGER.warning("Could not clean link for host %s", url_host(url) or "unknown")
        return None


async def clean_links(
    source_urls: list[str],
    proxy_url: str | None = None,
    store: RuleStore | None = None,
) -> list[str]:
    rules = store.list_rules() if store is not None else DEFAULT_RULES
    by_host = {host: rule for rule in rules for host in rule.hosts}
    targets = {rule.replacement for rule in rules if rule.enabled and rule.replacement}
    pending: list[tuple[str, LinkRule | None]] = []
    for url in source_urls:
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
            if parsed.scheme not in {"http", "https"} or not host:
                continue
            if parsed.username is not None or parsed.password is not None:
                continue
            if host not in by_host and (is_social_preview_url(url) or host in targets):
                continue
            pending.append((url, by_host.get(host)))
        except ValueError:
            continue
    if not pending:
        return []

    needs_http = any(_needs_http(url, rule) for url, rule in pending)
    cleaned: list[str] = []
    if needs_http:
        async with link_client(proxy_url) as client:
            for url, rule in pending:
                result = await _clean_one(url, rule, client, by_host)
                if result and result != url and result not in cleaned:
                    cleaned.append(result)
    else:
        for url, rule in pending:
            result = await _clean_one(url, rule, None, by_host)
            if result and result != url and result not in cleaned:
                cleaned.append(result)
    return cleaned
