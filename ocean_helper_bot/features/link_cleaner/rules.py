import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class RuleConflict(ValueError):
    pass


TRACKING_PARAM_NAMES = frozenset({
    "_ga",
    "_gl",
    "bsource",
    "buvid",
    "campaign",
    "campaignid",
    "dclid",
    "fbclid",
    "from",
    "from_source",
    "from_spmid",
    "gbraid",
    "gclid",
    "igshid",
    "is_story_h5",
    "mc_cid",
    "mc_eid",
    "mkt_tok",
    "msclkid",
    "oly_anon_id",
    "oly_enc_id",
    "plat_id",
    "rb_clickid",
    "ref",
    "referrer",
    "s_cid",
    "scm",
    "seid",
    "si",
    "soc_src",
    "soc_trk",
    "source",
    "spm",
    "spm_id_from",
    "spmid",
    "srsltid",
    "ttclid",
    "twclid",
    "trk",
    "unique_k",
    "up_id",
    "vd_source",
    "vero_conv",
    "vero_id",
    "wbraid",
    "wickedid",
    "yclid",
})
TRACKING_PARAM_PREFIXES = ("_hs", "utm_", "share_")

X_POST_PATH_PATTERN = r"^/(?:[^/]+|i/web)/status(?:es)?/\d+(?:/.*)?$"
PIXIV_ARTWORK_PATH_PATTERN = r"^/(?:[a-z]{2}/)?artworks/\d+(?:/.*)?$|^/member_illust\.php$"
X_TRACKING_PARAMS = ("s", "t", "ref_src", "ref_url", "cn", "reflog")
_LEGACY_OVERSEAS_DEFAULTS = {
    "x.com": ("lang", "q", "f"),
    "twitter.com": ("lang", "q", "f"),
    "pixiv.net": ("illust_id", "mode", "id", "p", "word", "lang"),
    "www.pixiv.net": ("illust_id", "mode", "id", "p", "word", "lang"),
}
SCHEMA_VERSION = 7


def is_tracking_param(name: str, extra_strip: tuple[str, ...] = ()) -> bool:
    lowered = name.lower()
    if lowered in TRACKING_PARAM_NAMES or lowered.startswith(TRACKING_PARAM_PREFIXES):
        return True
    return any(item.lower() == lowered for item in extra_strip)


def clean_tracking_params(url: str, extra_strip: tuple[str, ...] = ()) -> str:
    parsed = urlsplit(url)
    original = parse_qsl(parsed.query, keep_blank_values=True)
    kept = [
        (name, value)
        for name, value in original
        if not is_tracking_param(name, extra_strip)
    ]
    if kept == original:
        return url
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(kept, doseq=True),
            parsed.fragment,
        )
    )


def domain(value: str) -> str:
    parsed = urlsplit(value if "://" in value else "https://" + value)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("请输入域名，不包含路径、端口或参数。")
    host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    if len(host) > 253 or "." not in host or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in host.split(".")
    ):
        raise ValueError("请输入有效域名。")
    return host


def validate_url(value: str) -> str:
    if len(value) > 1800:
        raise ValueError("示例链接不能超过 1800 个字符。")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("请输入完整的 HTTP 或 HTTPS 链接。")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("链接不能包含用户名或密码。")
    host = domain(parsed.hostname)
    netloc = host + (f":{parsed.port}" if parsed.port is not None else "")
    if any(char.isspace() for char in value):
        raise ValueError("链接不能包含空白字符。")
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def validate_regex(value: str | None, *, label: str = "正则", max_length: int = 300) -> str | None:
    if value is None:
        return None
    pattern = value.strip()
    if not pattern:
        return None
    if len(pattern) > max_length or re.search(r"[\r\n\x00-\x1f]", pattern):
        raise ValueError(f"{label}不能超过 {max_length} 个字符，且不能包含换行或控制字符。")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{label}语法无效：{exc}") from exc
    return pattern


def validate_path_pattern(value: str | None) -> str | None:
    return validate_regex(value, label="路径正则", max_length=240)


def validate_rewrites(values) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for item in values:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("每条改写规则必须包含匹配正则与替换模板。")
        pattern = validate_regex(str(item[0]), label="改写正则", max_length=300)
        if not pattern:
            raise ValueError("改写正则不能为空。")
        replacement = str(item[1])
        if len(replacement) > 300 or re.search(r"[\r\n\x00-\x1f]", replacement):
            raise ValueError("替换模板不能超过 300 个字符，且不能包含换行或控制字符。")
        pairs.append((pattern, replacement))
    if len(pairs) > 20:
        raise ValueError("单个站点最多配置 20 条改写规则。")
    return tuple(pairs)


def parameter_names(values) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(values))
    if len(names) > 60 or sum(len(name) for name in names) > 600:
        raise ValueError("参数名单最多包含 60 个参数，总长度不能超过 600 个字符。")
    if any(not name or len(name) > 64 or re.search(r"[\s?&#=\x00-\x1f]", name) for name in names):
        raise ValueError("只填写参数名，用空格或换行分隔，不包含问号、等号或参数值。")
    return names


@dataclass(frozen=True)
class LinkRule:
    host: str
    aliases: tuple[str, ...] = ()
    expand_hosts: tuple[str, ...] = ()
    body_pattern: str | None = None
    rewrites: tuple[tuple[str, str], ...] = ()
    replacement: str | None = None
    path_pattern: str | None = None
    param_mode: str = "whitelist"
    allowed_params: tuple[str, ...] = ()
    strip_params: tuple[str, ...] = ()
    case_insensitive_params: tuple[str, ...] = ()
    drop_param_values: tuple[tuple[str, str], ...] = ()
    enabled: bool = True
    sample_url: str = ""
    revision: int = 0

    @property
    def hosts(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.host, *self.aliases, *self.expand_hosts)))

    def matches_path(self, path: str) -> bool:
        if not self.path_pattern:
            return True
        return bool(re.search(self.path_pattern, path or "/", re.IGNORECASE))

    def allows(self, name: str, value: str | None = None) -> bool:
        if value is not None and (name, value) in self.drop_param_values:
            return False
        if self.param_mode == "whitelist":
            lowered = name.lower()
            if any(item.lower() == lowered for item in self.case_insensitive_params):
                return any(item.lower() == lowered for item in self.allowed_params)
            return name in self.allowed_params
        if name in self.allowed_params:
            return True
        return not is_tracking_param(name, self.strip_params)


def encode(rule: LinkRule) -> str:
    return json.dumps(asdict(rule), ensure_ascii=False)


def decode(data: str) -> LinkRule:
    values = json.loads(data)
    values.pop("processor", None)
    values["aliases"] = tuple(values.get("aliases", ()))
    values["expand_hosts"] = tuple(values.get("expand_hosts", ()))
    values["rewrites"] = tuple((str(pair[0]), str(pair[1])) for pair in values.get("rewrites", ()))
    values["allowed_params"] = tuple(values.get("allowed_params", ()))
    values["strip_params"] = tuple(values.get("strip_params", ()))
    values["case_insensitive_params"] = tuple(values.get("case_insensitive_params", ()))
    values["drop_param_values"] = tuple(
        (str(pair[0]), str(pair[1])) for pair in values.get("drop_param_values", ())
    )
    values.setdefault("body_pattern", None)
    values.setdefault("path_pattern", None)
    values.setdefault("param_mode", "whitelist")
    return LinkRule(**values)


def apply_rewrites(url: str, rule: LinkRule) -> str:
    result = url
    for pattern, repl in rule.rewrites:
        result = re.sub(pattern, repl, result, count=1, flags=re.IGNORECASE)
    return result


def apply_rule(url: str, rule: LinkRule, *, allow_replacement: bool = True) -> str:
    rewritten = apply_rewrites(url, rule)
    parsed = urlsplit(rewritten)
    path_matched = rule.matches_path(parsed.path)
    # Domestic whitelist rules are scoped strictly to matched content paths so activity/invite pages stay untouched.
    if not path_matched and rule.param_mode == "whitelist":
        return url

    original = parse_qsl(parsed.query, keep_blank_values=True)
    kept = [(name, value) for name, value in original if rule.allows(name, value)]
    query = parsed.query if kept == original else urlencode(kept)
    netloc = parsed.netloc
    if allow_replacement and rule.replacement and path_matched:
        netloc = rule.replacement
        if parsed.port is not None:
            netloc += f":{parsed.port}"
    if rewritten == url and kept == original and netloc == parsed.netloc:
        return url
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))


DEFAULT_RULES = (
    # 京东：仅商品页
    LinkRule(
        "item.jd.com",
        aliases=("item.m.jd.com", "mitem.jd.hk", "item.jd.hk", "npcitem.jd.hk", "item.yiyaojd.com", "3.cn", "u.jd.com"),
        expand_hosts=("3.cn", "u.jd.com"),
        body_pattern=(
            r"(?:https?:)?//(?:(?:item\.m?|npcitem)\.jd\.(?:com|hk)|item\.yiyaojd\.com)/(?:product/)?\d{6,}\.html(?:\?[^\s\"'<>\\]*)?"
            r"|(?:https?:)?//(?:mall\.jd\.com/index-\d+\.html|shop\.m\.jd\.com/(?:shop/home)?\?[^\s\"'<>\\]*shopId=\d+[^\s\"'<>\\]*)"
        ),
        rewrites=(
            (
                r"^https?://(?:item\.m?\.jd\.com|mitem\.jd\.hk|item\.jd\.hk|npcitem\.jd\.hk)/(?:product/)?(\d{6,})\.html",
                r"https://item.jd.com/\1.html",
            ),
            (
                r"^https?://item\.m\.jd\.com/ware/view\.action\?(?=(?:[^#]*?&)?wareId=(\d{6,})(?:&|#|$))",
                r"https://item.jd.com/\1.html?",
            ),
        ),
        path_pattern=r"^/\d{6,}\.html$",
        param_mode="whitelist",
        sample_url="https://item.jd.com/12345678.html?utm_source=share",
    ),
    # 京东：仅店铺页
    LinkRule(
        "mall.jd.com",
        aliases=("shop.m.jd.com", "shop.jd.com"),
        rewrites=(
            (
                r"^https?://shop\.m\.jd\.com/(?:shop/home)?\?(?=(?:[^#]*?&)?shopId=(\d+)(?:&|#|$))",
                r"https://mall.jd.com/index-\1.html?",
            ),
        ),
        path_pattern=r"^/index-\d+\.html$",
        param_mode="whitelist",
        sample_url="https://mall.jd.com/index-1000000127.html?utm_source=share",
    ),
    # 淘宝：仅商品页
    LinkRule(
        "item.taobao.com",
        aliases=("h5.m.taobao.com", "main.m.taobao.com", "a.m.taobao.com", "e.tb.cn", "m.tb.cn", "tb.cn"),
        expand_hosts=("e.tb.cn", "m.tb.cn", "tb.cn"),
        body_pattern=(
            r"(?:https?:)?//(?:detail(?:\.m)?\.tmall\.(?:com|hk)|chaoshi\.detail\.tmall\.com|item\.taobao\.com|(?:h5|main)\.m\.taobao\.com)"
            r"/[^\s\"'<>\\]*?[?&]id=\d{6,}[^\s\"'<>\\]*"
            r"|(?:https?:)?//shop\.m\.taobao\.com/shop/shop_index\.htm\?[^\s\"'<>\\]+"
        ),
        rewrites=(
            (
                r"^https?://(?:h5|main)\.m\.taobao\.com/awp/core/detail\.htm",
                r"https://item.taobao.com/item.htm",
            ),
            (
                r"^https?://a\.m\.taobao\.com/i(\d{6,})\.htm\?",
                r"https://item.taobao.com/item.htm?id=\1&",
            ),
            (
                r"^https?://a\.m\.taobao\.com/i(\d{6,})\.htm(?=#|$)",
                r"https://item.taobao.com/item.htm?id=\1",
            ),
        ),
        path_pattern=r"^/item\.htm$",
        param_mode="whitelist",
        allowed_params=("id", "skuid"),
        case_insensitive_params=("skuid",),
        sample_url="https://item.taobao.com/item.htm?id=12345678&skuId=9876543210&spm=share",
    ),
    # 天猫：仅商品页
    LinkRule(
        "detail.tmall.com",
        aliases=("detail.m.tmall.com", "detail.tmall.hk", "chaoshi.detail.tmall.com"),
        rewrites=(
            (
                r"^https?://detail\.m\.tmall\.com/item\.htm",
                r"https://detail.tmall.com/item.htm",
            ),
        ),
        path_pattern=r"^/item\.htm$",
        param_mode="whitelist",
        allowed_params=("id", "skuid"),
        case_insensitive_params=("skuid",),
        sample_url="https://detail.tmall.com/item.htm?id=12345678&skuId=9876543210&spm=share",
    ),
    # 淘宝：仅店铺页
    LinkRule(
        "shop.m.taobao.com",
        path_pattern=r"^/shop/shop_index\.htm$",
        param_mode="whitelist",
        allowed_params=("shop_id", "user_id"),
        sample_url="https://shop.m.taobao.com/shop/shop_index.htm?shop_id=123456&spm=share",
    ),
    # B 站：视频、UP 主页、动态
    LinkRule(
        "www.bilibili.com",
        aliases=("bilibili.com", "m.bilibili.com", "space.bilibili.com", "t.bilibili.com", "b23.tv", "acg.tv"),
        expand_hosts=("b23.tv", "acg.tv"),
        body_pattern=(
            r"(?:https?:)?//(?:(?:www|m|space|t)\.)?bilibili\.com/(?:video/(?:BV[0-9A-Za-z]{10}|av\d+)|opus/\d+|dynamic/\d+|space/\d+|\d+)[^\s\"'<>\\]*"
            r"|/video/(?:BV[0-9A-Za-z]{10}|av\d+)(?=[/?#\s\"'<>]|$)[^\s\"'<>\\]*"
        ),
        rewrites=(
            (
                r"^https?://(?:(?:www|m)\.)?bilibili\.com/(?:[a-z]{2}(?:-[A-Za-z]+)?)(/video/|/opus/)",
                r"https://www.bilibili.com\1",
            ),
            (r"^https?://(?:m\.)?bilibili\.com(/video/|/opus/)", r"https://www.bilibili.com\1"),
            (r"^https?://m\.bilibili\.com/space/(\d+)", r"https://space.bilibili.com/\1"),
            (r"^https?://m\.bilibili\.com/dynamic/(\d+)", r"https://t.bilibili.com/\1"),
        ),
        path_pattern=r"^(?:/video/(?:BV[0-9A-Za-z]{10}|av\d+)/?|/opus/\d+/?|/\d+(?:/(?:dynamic|video|article|lists|favlist|channel).*)?/?)$",
        param_mode="whitelist",
        allowed_params=("p", "t"),
        sample_url="https://www.bilibili.com/video/BV1SGad6WEWn?p=2&t=90&vd_source=share",
    ),
    # 微信公众号：文章与合集
    LinkRule(
        "mp.weixin.qq.com",
        aliases=("w.url.cn", "mmbizurl.cn", "url.cn"),
        expand_hosts=("w.url.cn", "mmbizurl.cn", "url.cn"),
        body_pattern=r"https?://mp\.weixin\.qq\.com/(?:s(?:/[A-Za-z0-9_-]+|\?[^\s\"'<>\\]*)|mp/appmsgalbum[^\s\"'<>\\]*)",
        path_pattern=r"^/(?:s(?:/[A-Za-z0-9_-]+)?|mp/appmsgalbum)/?$",
        param_mode="whitelist",
        allowed_params=("__biz", "mid", "idx", "sn", "action", "album_id"),
        sample_url="https://mp.weixin.qq.com/s/AbCdEfGhIjKlMnOpQrStUv?chksm=123&mpshare=1&scene=1",
    ),
    # 贴吧：帖子、吧主页、用户主页
    LinkRule(
        "tieba.baidu.com",
        aliases=(
            "c.tieba.baidu.com",
            "tiebac.baidu.com",
            "wapp.baidu.com",
            "jump2.bdimg.com",
            "jump.bdimg.com",
            "dwz.cn",
            "mr.baidu.com",
        ),
        expand_hosts=("dwz.cn", "mr.baidu.com"),
        body_pattern=(
            r"(?:https?:)?//(?:(?:c\.)?tieba|tiebac|wapp)\.baidu\.com/"
            r"(?:p/\d+|f\?[^\s\"'<>\\]+|mo/q/[^\s\"'<>\\]+|home/main[^\s\"'<>\\]*)[^\s\"'<>\\]*"
        ),
        rewrites=(
            (r"^https?://(?:c\.tieba|tiebac|wapp)\.baidu\.com(?=[/?#]|$)", r"https://tieba.baidu.com"),
            (r"^https?://jump2?\.bdimg\.com(/p/\d+)(?=[/?#]|$)", r"https://tieba.baidu.com\1"),
            (
                r"^https?://tieba\.baidu\.com/(?:mo/q/(?:m|posts)|f)\?(?=(?:[^#]*?&)?kz=(\d+)(?:&|#|$))",
                r"https://tieba.baidu.com/p/\1?",
            ),
        ),
        path_pattern=r"^/(?:p/\d+|f|home/main)/?$",
        param_mode="whitelist",
        allowed_params=("kw", "pn", "pid", "cid", "see_lz", "tab", "id", "un"),
        drop_param_values=(("see_lz", ""), ("see_lz", "0")),
        sample_url="https://tieba.baidu.com/p/8912345678?share=9105&fr=sharewise&see_lz=0&unique=abc",
    ),
    # 小红书：帖子（笔记）、用户主页
    LinkRule(
        "www.xiaohongshu.com",
        aliases=("xiaohongshu.com", "m.xiaohongshu.com", "xhslink.com", "xhslink.cn"),
        expand_hosts=("xhslink.com", "xhslink.cn"),
        body_pattern=r"(?:https?:)?//(?:(?:www|m)\.)?xiaohongshu\.com/(?:explore|discovery/item|user/profile)/[^\s\"'<>\\]+",
        rewrites=(
            (r"^https?://(?:m\.)?xiaohongshu\.com(?=[/?#]|$)", r"https://www.xiaohongshu.com"),
            (
                r"^https?://www\.xiaohongshu\.com/discovery/item/([0-9a-zA-Z]{24})/?(?=[?#]|$)",
                r"https://www.xiaohongshu.com/explore/\1",
            ),
        ),
        path_pattern=r"^/(?:explore/[0-9a-zA-Z]{24}|user/profile/[0-9a-zA-Z]{24}(?:/[0-9a-zA-Z]{24})?)/?$",
        param_mode="whitelist",
        allowed_params=("xsec_token", "xsec_source"),
        sample_url="https://www.xiaohongshu.com/explore/65a1b2c3d4e5f60718293a4b?xsec_token=token123&xsec_source=app_share&appuid=999&xhsshare=CopyLink",
    ),
    # 网易云音乐：歌曲、歌单、专辑、电台、主页等核心路由
    LinkRule(
        "music.163.com",
        aliases=("y.music.163.com", "m.music.163.com", "163cn.tv"),
        expand_hosts=("163cn.tv",),
        body_pattern=r"(?:https?:)?//(?:[ym]\.)?music\.163\.com/(?:#/|m/)?[^\s\"'<>\\]+",
        rewrites=(
            (r"^https?://[ym]\.music\.163\.com(?=[/?#]|$)", r"https://music.163.com"),
            (r"^https?://music\.163\.com/#/", r"https://music.163.com/"),
            (
                r"^https?://music\.163\.com/m/((?:song|playlist|album|artist|mv|program|djradio|radio|dj|video|user/home)(?=[/?#]|$))",
                r"https://music.163.com/\1",
            ),
            (
                r"^https?://music\.163\.com/(song|playlist|album|artist|mv|program|djradio|radio|dj)/(\d+)/?\?",
                r"https://music.163.com/\1?id=\2&",
            ),
            (
                r"^https?://music\.163\.com/(song|playlist|album|artist|mv|program|djradio|radio|dj)/(\d+)/?(?=#|$)",
                r"https://music.163.com/\1?id=\2",
            ),
        ),
        path_pattern=r"^/(?:song|playlist|album|artist|mv|program|djradio|radio|dj|video|user/home)/?$",
        param_mode="whitelist",
        allowed_params=("id",),
        sample_url="https://y.music.163.com/m/song?id=185668&uct2=secret&userid=12345&dlt=0846",
    ),
    # Pixiv：国外黑名单，仅作品页替换预览域名
    LinkRule(
        "pixiv.net",
        aliases=("touch.pixiv.net",),
        replacement="phixiv.net",
        path_pattern=PIXIV_ARTWORK_PATH_PATTERN,
        param_mode="blacklist",
        sample_url="https://pixiv.net/member_illust.php?illust_id=12345678&mode=medium&utm_source=share",
    ),
    LinkRule(
        "www.pixiv.net",
        replacement="www.phixiv.net",
        path_pattern=PIXIV_ARTWORK_PATH_PATTERN,
        param_mode="blacklist",
        sample_url="https://www.pixiv.net/artworks/12345678?utm_source=share",
    ),
    # X / Twitter：国外黑名单，仅帖子页替换预览域名
    LinkRule(
        "x.com",
        aliases=("www.x.com", "m.x.com", "mobile.x.com"),
        replacement="fixupx.com",
        path_pattern=X_POST_PATH_PATTERN,
        param_mode="blacklist",
        strip_params=X_TRACKING_PARAMS,
        sample_url="https://x.com/example/status/123456789?s=20&t=share&lang=ja",
    ),
    LinkRule(
        "twitter.com",
        aliases=("www.twitter.com", "m.twitter.com", "mobile.twitter.com"),
        replacement="fxtwitter.com",
        path_pattern=X_POST_PATH_PATTERN,
        param_mode="blacklist",
        strip_params=X_TRACKING_PARAMS,
        sample_url="https://twitter.com/example/status/123456789?s=20&lang=en",
    ),
)

DEFAULT_BY_HOST = {host: rule for rule in DEFAULT_RULES for host in rule.hosts}


class RuleStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError("Link rules database requires a newer application version")
            if version == 0:
                connection.execute("CREATE TABLE rules (host TEXT PRIMARY KEY, data TEXT NOT NULL)")
                connection.execute("CREATE TABLE rule_hosts (host TEXT PRIMARY KEY, rule_host TEXT NOT NULL)")
                connection.execute(
                    "CREATE TABLE changes (id INTEGER PRIMARY KEY AUTOINCREMENT, host TEXT NOT NULL, "
                    "before_data TEXT, after_data TEXT, undone INTEGER NOT NULL DEFAULT 0, "
                    "is_undo INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                )
                for rule in DEFAULT_RULES:
                    self._put(connection, replace(rule, revision=-1))
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version < SCHEMA_VERSION:
                self._migrate_to_latest(connection)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @classmethod
    def _migrate_to_latest(cls, connection: sqlite3.Connection) -> None:
        host_owners = {
            row[0]: row[1] for row in connection.execute("SELECT host, rule_host FROM rule_hosts").fetchall()
        }
        rows = connection.execute("SELECT data FROM rules").fetchall()
        for row in rows:
            rule = decode(row["data"])
            default = DEFAULT_BY_HOST.get(rule.host)
            if default is None:
                continue
            updated = rule
            if default.expand_hosts:
                safe_expand = tuple(
                    host for host in default.expand_hosts if host_owners.get(host, rule.host) == rule.host
                )
                merged_expand = tuple(dict.fromkeys((*updated.expand_hosts, *safe_expand)))
                updated = replace(updated, expand_hosts=merged_expand)
            if default.body_pattern and (updated.revision == -1 or not updated.body_pattern):
                updated = replace(updated, body_pattern=default.body_pattern)
            if default.rewrites:
                if updated.revision == -1 or not updated.rewrites:
                    updated = replace(updated, rewrites=default.rewrites)
                elif rule.host == "www.bilibili.com":
                    locale_rewrite = default.rewrites[0]
                    if locale_rewrite not in updated.rewrites:
                        updated = replace(updated, rewrites=(locale_rewrite, *updated.rewrites))
            if default.path_pattern and updated.path_pattern is None:
                if rule.host not in {"x.com", "twitter.com", "pixiv.net", "www.pixiv.net"} or updated.replacement == default.replacement:
                    updated = replace(updated, path_pattern=default.path_pattern)
            if not updated.case_insensitive_params and default.case_insensitive_params:
                updated = replace(updated, case_insensitive_params=default.case_insensitive_params)
            if not updated.drop_param_values and default.drop_param_values:
                updated = replace(updated, drop_param_values=default.drop_param_values)
            if default.aliases:
                safe_aliases = tuple(
                    host for host in default.aliases if host_owners.get(host, rule.host) == rule.host
                )
                merged_aliases = tuple(dict.fromkeys((*updated.aliases, *safe_aliases)))
                updated = replace(updated, aliases=merged_aliases)

            old_params = _LEGACY_OVERSEAS_DEFAULTS.get(rule.host)
            if old_params is not None and updated.allowed_params == old_params:
                updated = replace(
                    updated,
                    param_mode="blacklist",
                    allowed_params=(),
                    strip_params=default.strip_params,
                )

            if (
                rule.host == "www.bilibili.com"
                and updated.sample_url == "https://www.bilibili.com/video/BV1SGad6WEWn/?p=2&t=90&vd_source=share"
            ):
                updated = replace(updated, sample_url=default.sample_url)

            if updated != rule:
                cls._put(connection, updated)
                for host in updated.hosts:
                    host_owners[host] = updated.host

        existing_hosts = set(host_owners)
        for rule in DEFAULT_RULES:
            if rule.host in existing_hosts or any(item in existing_hosts for item in rule.hosts):
                continue
            cls._put(connection, replace(rule, revision=-1))
            existing_hosts.update(rule.hosts)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _put(connection, rule: LinkRule):
        connection.execute("INSERT OR REPLACE INTO rules VALUES (?, ?)", (rule.host, encode(rule)))
        connection.execute("DELETE FROM rule_hosts WHERE rule_host = ?", (rule.host,))
        connection.executemany(
            "INSERT INTO rule_hosts VALUES (?, ?)",
            [(host, rule.host) for host in rule.hosts],
        )

    def list_rules(self) -> list[LinkRule]:
        with self._connect() as connection:
            return [decode(row[0]) for row in connection.execute("SELECT data FROM rules ORDER BY host")]

    def find(self, host: str) -> LinkRule | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT r.data FROM rules r JOIN rule_hosts h ON r.host = h.rule_host WHERE h.host = ?",
                (host.lower().rstrip("."),),
            ).fetchone()
            return decode(row[0]) if row else None

    @staticmethod
    def _check_cycles(connection, rule: LinkRule):
        rules = [decode(item[0]) for item in connection.execute("SELECT data FROM rules")]
        hosts = {host: item for item in rules if item.host != rule.host for host in item.hosts}
        for host in rule.hosts:
            hosts[host] = rule
        current, seen = rule, set()
        while current.enabled and current.replacement and current.replacement not in current.hosts:
            if current.host in seen:
                raise ValueError("域名替换会形成循环，请更换目标域名。")
            seen.add(current.host)
            current = hosts.get(current.replacement)
            if current is None:
                break

    def save(self, rule: LinkRule) -> tuple[LinkRule, int]:
        if rule.param_mode not in {"whitelist", "blacklist"}:
            raise ValueError("未知的参数清理模式。")
        rule = replace(
            rule,
            host=domain(rule.host),
            aliases=tuple(domain(host) for host in rule.aliases),
            expand_hosts=tuple(domain(host) for host in rule.expand_hosts),
            body_pattern=validate_regex(rule.body_pattern, label="正文提取正则", max_length=400),
            rewrites=validate_rewrites(rule.rewrites),
            replacement=domain(rule.replacement) if rule.replacement else None,
            path_pattern=validate_path_pattern(rule.path_pattern),
            allowed_params=parameter_names(rule.allowed_params),
            strip_params=parameter_names(rule.strip_params),
            case_insensitive_params=parameter_names(rule.case_insensitive_params),
            sample_url=validate_url(rule.sample_url),
        )
        if (urlsplit(rule.sample_url).hostname or "").lower().rstrip(".") not in rule.hosts:
            raise ValueError("示例链接必须属于当前站点。")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT data FROM rules WHERE host = ?", (rule.host,)).fetchone()
            before = decode(row[0]) if row else None
            if (before.revision if before else 0) != rule.revision:
                raise RuleConflict("规则已被修改，请重新打开后编辑。")
            for host in rule.hosts:
                owner = connection.execute(
                    "SELECT rule_host FROM rule_hosts WHERE host = ?",
                    (host,),
                ).fetchone()
                if owner and owner[0] != rule.host:
                    raise RuleConflict("这个域名已经属于其他站点规则。")
            self._check_cycles(connection, rule)
            cursor = connection.execute(
                "INSERT INTO changes(host, before_data) VALUES (?, ?)",
                (rule.host, encode(before) if before else None),
            )
            rule = replace(rule, revision=cursor.lastrowid)
            self._put(connection, rule)
            connection.execute(
                "UPDATE changes SET after_data = ? WHERE id = ?",
                (encode(rule), rule.revision),
            )
            return rule, rule.revision

    def delete(self, rule: LinkRule) -> int:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT data FROM rules WHERE host = ?", (rule.host,)).fetchone()
            if not row or decode(row[0]).revision != rule.revision:
                raise RuleConflict("规则已被修改，请重新打开后操作。")
            cursor = connection.execute(
                "INSERT INTO changes(host, before_data) VALUES (?, ?)",
                (rule.host, row[0]),
            )
            connection.execute("DELETE FROM rule_hosts WHERE rule_host = ?", (rule.host,))
            connection.execute("DELETE FROM rules WHERE host = ?", (rule.host,))
            return cursor.lastrowid

    def latest_change(self) -> int | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT c.id FROM changes c WHERE c.undone = 0 AND c.is_undo = 0 "
                "AND c.id = (SELECT MAX(n.id) FROM changes n WHERE n.host = c.host) ORDER BY c.id DESC LIMIT 1"
            ).fetchone()
            return row[0] if row else None

    def undo(self, change_id: int) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM changes WHERE id = ?", (change_id,)).fetchone()
            if not row or row["undone"] or row["is_undo"]:
                raise RuleConflict("这次修改已经撤销或不存在。")
            latest = connection.execute(
                "SELECT MAX(id) FROM changes WHERE host = ?",
                (row["host"],),
            ).fetchone()[0]
            if latest != change_id:
                raise RuleConflict("这个站点已有后续修改，不能覆盖它。")
            cursor = connection.execute(
                "INSERT INTO changes(host, before_data, after_data, is_undo) VALUES (?, ?, ?, 1)",
                (row["host"], row["after_data"], row["before_data"]),
            )
            connection.execute("DELETE FROM rule_hosts WHERE rule_host = ?", (row["host"],))
            connection.execute("DELETE FROM rules WHERE host = ?", (row["host"],))
            if row["before_data"]:
                restored = replace(decode(row["before_data"]), revision=cursor.lastrowid)
                self._check_cycles(connection, restored)
                try:
                    self._put(connection, restored)
                except sqlite3.IntegrityError as exc:
                    raise RuleConflict("原域名已被其他规则使用，无法撤销。") from exc
                connection.execute(
                    "UPDATE changes SET after_data = ? WHERE id = ?",
                    (encode(restored), cursor.lastrowid),
                )
            connection.execute("UPDATE changes SET undone = 1 WHERE id = ?", (change_id,))
