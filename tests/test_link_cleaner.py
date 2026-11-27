import html
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from telegram import Bot, Message, Update
from telegram.request import BaseRequest

from ocean_helper_bot.features.link_cleaner.handler import handle_message
from ocean_helper_bot.features.link_cleaner.rules import LinkRule, apply_rule
from ocean_helper_bot.features.link_cleaner.service import clean_links, transform_url


class RecordingTelegramRequest(BaseRequest):
    def __init__(self):
        self.sent_messages = []

    @property
    def read_timeout(self):
        return 5.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        if url.endswith("/getMe"):
            result = {"id": 123, "is_bot": True, "first_name": "TestBot"}
        elif url.endswith("/sendMessage"):
            payload = json.loads(request_data.json_payload)
            self.sent_messages.append(payload)
            result = {
                "message_id": 11,
                "date": 0,
                "chat": {"id": int(payload["chat_id"]), "type": "supergroup"},
                "text": payload["text"],
            }
        else:
            raise AssertionError(f"Unexpected Telegram method: {url.rsplit('/', 1)[-1]}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class LinkEngineTests(unittest.IsolatedAsyncioTestCase):
    async def _reply_payloads(self, text=None, **message_fields):
        request = RecordingTelegramRequest()
        async with Bot(
            "123:offline-test-token",
            request=request,
            get_updates_request=RecordingTelegramRequest(),
        ) as bot:
            message = Message.de_json(
                {
                    "message_id": 10,
                    "date": 0,
                    "chat": {"id": -100123, "type": "supergroup"},
                    "from": {"id": 1, "is_bot": False, "first_name": "User"},
                    "text": text,
                    "message_thread_id": 27,
                    "is_topic_message": True,
                    **message_fields,
                },
                bot,
            )
            context = SimpleNamespace(application=SimpleNamespace(bot_data={"proxy_url": None}))
            await handle_message(Update(1, message=message), context)
        return request.sent_messages

    def test_declarative_rewrites_path_guard_and_param_modes(self):
        # Strict whitelist + case-insensitive param + default-value drop + regex rewrite
        strict_rule = LinkRule(
            "example.com",
            aliases=("m.example.com",),
            rewrites=((r"^https?://m\.example\.com/m/(\d+)", r"https://example.com/item/\1"),),
            param_mode="whitelist",
            allowed_params=("id", "skuid", "see_lz"),
            case_insensitive_params=("skuid",),
            drop_param_values=(("see_lz", "0"), ("see_lz", "")),
        )
        self.assertEqual(
            apply_rule("https://m.example.com/m/42?skuId=9&see_lz=0&junk=1#top", strict_rule),
            "https://example.com/item/42?skuId=9#top",
        )
        self.assertEqual(
            apply_rule("https://example.com/item/42?see_lz=1&junk=1", strict_rule),
            "https://example.com/item/42?see_lz=1",
        )

        # Path-guarded replacement + blacklist mode (e.g. X posts vs /intent/follow)
        guarded_rule = LinkRule(
            "social.test",
            replacement="fix.social.test",
            path_pattern=r"^/[^/]+/status/\d+",
            param_mode="blacklist",
            strip_params=("s", "t", "ref_src"),
        )
        self.assertEqual(
            apply_rule("https://social.test/alice/status/1?s=20&t=tok&lang=ja", guarded_rule),
            "https://fix.social.test/alice/status/1?lang=ja",
        )
        self.assertEqual(
            apply_rule("https://social.test/intent/follow?screen_name=alice&ref_src=tw", guarded_rule),
            "https://social.test/intent/follow?screen_name=alice",
        )

    async def test_x_intent_and_non_post_links_are_not_broken(self):
        self.assertEqual(await clean_links(["https://x.com/intent/follow?screen_name=landiantech"]), [])
        self.assertEqual(
            await clean_links(["https://x.com/intent/follow?screen_name=landiantech&ref_src=twsrc&s=20"]),
            ["https://x.com/intent/follow?screen_name=landiantech"],
        )
        self.assertEqual(await clean_links(["https://x.com/elonmusk"]), [])
        self.assertEqual(
            await clean_links(["https://x.com/user/status/123?s=20&t=abc&lang=ja"]),
            ["https://fixupx.com/user/status/123?lang=ja"],
        )

    async def test_generic_short_link_expander_handles_login_body_and_redispatch(self):
        short_rule = LinkRule(
            "site.test",
            expand_hosts=("s.test",),
            body_pattern=r"https?://other\.test/item/\d+[^\s\"'<>]*",
            param_mode="whitelist",
            allowed_params=("p",),
        )
        other_rule = LinkRule(
            "other.test",
            param_mode="whitelist",
            allowed_params=("id",),
        )
        by_host = {h: r for r in (short_rule, other_rule) for h in r.hosts}

        def respond(request):
            url = str(request.url)
            if url == "https://s.test/to-login?p=3&drop=1":
                return httpx.Response(302, headers={"Location": "https://site.test/post/1/?p=1&junk=x"})
            if url == "https://site.test/post/1/?p=1&junk=x":
                return httpx.Response(302, headers={"Location": "https://site.test/login?redirectPath=/ignored"})
            if url == "https://s.test/body-cross":
                return httpx.Response(
                    200,
                    text='<script>var u="https:\\/\\/other.test\\/item\\/9?id=7&spm=track";</script>',
                    headers={"Content-Type": "text/html"},
                )
            if url == "https://s.test/to-activity":
                return httpx.Response(302, headers={"Location": "https://promo.site.test/invite?token=keep"})
            if url == "https://s.test/to-non-target-path":
                return httpx.Response(302, headers={"Location": "https://site.test/activity/99?token=keep"})
            return httpx.Response(200, text="unresolved", headers={"Content-Type": "text/html"})

        scoped_rule = LinkRule(
            "site.test",
            expand_hosts=("s.test",),
            body_pattern=r"https?://other\.test/item/\d+[^\s\"'<>]*",
            path_pattern=r"^/post/\d+$",
            param_mode="whitelist",
            allowed_params=("p",),
        )
        scoped_by_host = {h: r for r in (scoped_rule, other_rule) for h in r.hosts}

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
            # Skips /login, strips expanded trailing slash, keeps explicit allowed param p=3
            self.assertEqual(
                await transform_url("https://s.test/to-login?p=3&drop=1", scoped_rule, client, by_host=scoped_by_host),
                "https://site.test/post/1?p=3",
            )
            # Extracts URL from escaped HTML body and re-dispatches to other_rule
            self.assertEqual(
                await transform_url("https://s.test/body-cross", scoped_rule, client, by_host=scoped_by_host),
                "https://other.test/item/9?id=7",
            )
            # Short link landing on unconfigured promo host or non-target path leaves original short link intact
            self.assertEqual(
                await transform_url("https://s.test/to-activity", scoped_rule, client, by_host=scoped_by_host),
                "https://s.test/to-activity",
            )
            self.assertEqual(
                await transform_url("https://s.test/to-non-target-path", scoped_rule, client, by_host=scoped_by_host),
                "https://s.test/to-non-target-path",
            )
            # Direct link on non-target path of a domestic whitelist rule stays untouched
            self.assertEqual(
                await transform_url("https://site.test/activity/99?token=keep", scoped_rule, client, by_host=scoped_by_host),
                "https://site.test/activity/99?token=keep",
            )
            # Unresolved short link raises ValueError (which clean_links swallows without replying)
            with self.assertRaises(ValueError):
                await transform_url("https://s.test/stuck", scoped_rule, client, by_host=scoped_by_host)

    async def test_message_extraction_truncation_and_reply_format(self):
        payloads = await self._reply_payloads(
            "看这个（https://x.com/user/status/123?s=20），还有 https://music.163.com/#/song?id=185668&uct2=x"
        )
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        expected = [
            "https://fixupx.com/user/status/123",
            "https://music.163.com/song?id=185668",
        ]
        self.assertEqual(
            payload["text"].splitlines(),
            [f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>' for url in expected],
        )
        self.assertEqual(json.loads(payload["link_preview_options"]), {"is_disabled": False, "url": expected[0]})
        self.assertEqual(json.loads(payload["reply_parameters"])["message_id"], 10)
        self.assertEqual(int(payload["message_thread_id"]), 27)


if __name__ == "__main__":
    unittest.main()
