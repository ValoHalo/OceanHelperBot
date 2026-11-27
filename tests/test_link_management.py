import gc
import json
import tempfile
import unittest
from pathlib import Path

from telegram import Update
from telegram.ext import Application, ExtBot
from telegram.request import BaseRequest

from ocean_helper_bot.config import Settings
from ocean_helper_bot.features import register_features
from ocean_helper_bot.features.link_cleaner.management import MENU_KEY, STORE_KEY


class TelegramStub(BaseRequest):
    def __init__(self):
        self.calls = []
        self.messages = {}
        self.counter = 100

    @property
    def read_timeout(self):
        return 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        method = url.rsplit("/", 1)[-1]
        payload = json.loads(request_data.json_payload) if request_data else {}
        self.calls.append((method, payload))
        if method == "getMe":
            result = {"id": 123, "is_bot": True, "first_name": "Bot", "username": "OfflineBot"}
        elif method in {"sendMessage", "editMessageText"}:
            if method == "sendMessage":
                self.counter += 1
                message_id = self.counter
            else:
                message_id = int(payload["message_id"])
            chat_id = int(payload["chat_id"])
            result = {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"},
                "from": {"id": 123, "is_bot": True, "first_name": "Bot"},
                "text": payload["text"],
            }
            if payload.get("reply_markup"):
                markup = json.loads(payload["reply_markup"])
                if "inline_keyboard" in markup:
                    result["reply_markup"] = markup
            self.messages[message_id] = result
        elif method == "answerCallbackQuery":
            result = True
        else:
            raise AssertionError("Unexpected Telegram API method: " + method)
        return 200, json.dumps({"ok": True, "result": result}).encode()


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(gc.collect)
        self.request = TelegramStub()
        bot = ExtBot("123:offline", request=self.request, get_updates_request=TelegramStub())
        self.app = Application.builder().bot(bot).build()
        settings = Settings(
            "123:offline",
            owner_id=1,
            github_state_path=Path(self.directory.name) / "github.sqlite3",
            link_cleaner_state_path=Path(self.directory.name) / "links.sqlite3",
        )
        self.app.bot_data.update(settings=settings, proxy_url=None)
        register_features(self.app)
        self.errors = []

        async def on_error(update, context):
            self.errors.append(context.error)

        self.app.add_error_handler(on_error)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.store = self.app.bot_data[STORE_KEY]
        self.update_id = 0

    async def send(self, text, user=1, chat=1, reply=None):
        self.update_id += 1
        message = {
            "message_id": self.update_id,
            "date": 0,
            "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"},
            "from": {"id": user, "is_bot": False, "first_name": "User"},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if reply:
            message["reply_to_message"] = self.request.messages[reply]
        await self.app.process_update(Update.de_json({"update_id": self.update_id, "message": message}, self.app.bot))
        self.assertEqual(self.errors, [])

    @property
    def menu(self):
        return self.app.user_data[1][MENU_KEY]

    def callback_data(self, label):
        message = self.request.messages[self.menu["message"]]
        for row in message["reply_markup"]["inline_keyboard"]:
            for button in row:
                if label in button["text"]:
                    return button["callback_data"]
        self.fail("Missing button: " + label)

    async def click(self, label=None, data=None, user=1, message_id=None):
        data = data or self.callback_data(label)
        message_id = message_id or self.menu["message"]
        self.update_id += 1
        query = {
            "id": str(self.update_id),
            "from": {"id": user, "is_bot": False, "first_name": "User"},
            "chat_instance": "offline",
            "message": self.request.messages[message_id],
            "data": data,
        }
        await self.app.process_update(Update.de_json({"update_id": self.update_id, "callback_query": query}, self.app.bot))
        self.assertEqual(self.errors, [])

    async def test_owner_private_gate_and_cancel(self):
        await self.send("/whitelist x.com --clear", user=2, chat=2)
        await self.send("/whitelist x.com --clear", chat=-100)
        self.assertEqual(self.store.find("x.com").param_mode, "blacklist")

        await self.send("/replacelink x.com")
        await self.send("mirror.example.com", reply=self.menu["prompt"])
        await self.send("/cancel")
        self.assertNotIn(MENU_KEY, self.app.user_data[1])
        self.assertEqual(self.store.find("x.com").replacement, "fixupx.com")

    async def test_add_edit_rewrite_expand_and_undo_workflow(self):
        # Add new rule via wizard, enable short-link expansion, save and undo
        await self.send("/addlink")
        await self.send("https://new.example.com/item?id=42&tracking=drop", reply=self.menu["prompt"])
        await self.click("不额外替换")
        await self.click("id")
        await self.click("返回规则")
        await self.click("开启短链展开")
        self.assertIn("new.example.com", self.menu["draft"].expand_hosts)
        await self.click("返回规则")
        await self.click("关闭短链展开")
        await self.click("保存规则")
        self.assertEqual(self.store.find("new.example.com").allowed_params, ("id",))
        await self.click("撤销这次修改")
        self.assertIsNone(self.store.find("new.example.com"))

        # Edit whitelist, replacement, and path pattern; verify group message uses updated rule
        await self.send("/whitelist x.com ref")
        await self.click("保存规则")
        await self.send("/replacelink x.com mirror.example.com")
        await self.click("路径限制")
        await self.click("全站生效")
        await self.click("保存规则")
        self.assertIsNone(self.store.find("x.com").path_pattern)

        await self.send("https://x.com/elonmusk?ref=keep&lang=ja", user=2, chat=-100)
        last = [payload for method, payload in self.request.calls if method == "sendMessage"][-1]
        self.assertIn("https://mirror.example.com/elonmusk?ref=keep", last["text"])
        self.assertNotIn("lang=", last["text"])
