"""The web server next to the bot: the hands-free voice page, the Teams endpoint,
private download links for documents, and the Teams app package.

Telegram opens /talk inside the app. The page listens, sends what you said to
/api/talk, plays Ragnar's spoken reply straight away and starts listening again.
Every request is checked: only the owner gets an answer.
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl, quote

from aiohttp import web

from . import home, voice

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("static") / "talk.html"
HOME = Path(__file__).with_name("static") / "home.html"
ICON_V = "2"  # bump when the icon changes, so phones fetch the new one
PRIVACY = Path(__file__).parent.parent / "docs" / "privacy.html"
FILE_DAYS = 7  # download links for documents stop working after this
MAX_AUDIO = 15 * 1024 * 1024
KEY_DAYS = 30
EXTENSIONS = {"webm": "webm", "mp4": "mp4", "ogg": "ogg", "mpeg": "mp3", "wav": "wav"}


def check_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> int | None:
    """Telegram signs the Mini App's initData with the bot token. Returns the user id if valid."""
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(expected, received):
        return None
    if time.time() - int(fields.get("auth_date", 0)) > max_age:
        return None
    return json.loads(fields.get("user", "{}")).get("id")


def _sign(bot_token: str, owner_id: int, expires: int) -> str:
    return hmac.new(bot_token.encode(), f"talk:{owner_id}:{expires}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def make_key(bot_token: str, owner_id: int) -> str:
    """Link key for opening the page in a normal browser instead of inside Telegram."""
    expires = int(time.time()) + KEY_DAYS * 86400
    return f"{expires}.{_sign(bot_token, owner_id, expires)}"


def check_key(key: str, bot_token: str, owner_id: int) -> bool:
    expires, _, sig = key.partition(".")
    if not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(sig, _sign(bot_token, owner_id, int(expires)))


class WebApp:
    def __init__(self, bot):
        self.bot = bot  # the assistant's Bot (main.py): agent, db, config, approvals
        self.config = bot.config
        self.app = web.Application(client_max_size=MAX_AUDIO)
        self.app.add_routes([web.get("/", self.page), web.get("/talk", self.page),
                             web.post("/api/talk", self.talk),
                             web.post("/api/messages", self.teams_message),
                             web.get("/files/{token}/{name}", self.download),
                             web.get("/teams/app.zip", self.teams_package),
                             web.get("/privacy", self.privacy),
                             web.get("/home", self.home_page),
                             web.get("/api/home", self.api(self.home_summary)),
                             web.post("/api/action", self.api(self.home_action)),
                             web.post("/api/tasks/{id}/toggle", self.api(self.task_toggle)),
                             web.get("/api/mail", self.api(self.mail)),
                             web.post("/api/mail/archive", self.api(self.mail_archive)),
                             web.get("/api/shipments", self.api(self.shipments)),
                             web.post("/api/shipments/{id}", self.api(self.shipment_update)),
                             web.get("/api/projects/{id}", self.api(self.project)),
                             web.post("/api/projects/{id}/items", self.api(self.project_add)),
                             web.post("/api/items/{id}/toggle", self.api(self.item_toggle)),
                             web.post("/api/items/{id}", self.api(self.item_update)),
                             web.post("/api/items/{id}/delete", self.api(self.item_delete)),
                             web.get("/api/projects", self.api(self.project_list)),
                             web.post("/api/projects", self.api(self.project_create)),
                             web.post("/api/projects/{id}", self.api(self.project_rename)),
                             web.post("/api/projects/{id}/delete", self.api(self.project_delete)),
                             web.get("/api/expenses", self.api(self.expenses)),
                             web.post("/api/expenses", self.api(self.expense_add)),
                             web.post("/api/expenses/{id}/delete", self.api(self.expense_delete)),
                             web.post("/api/expense-categories", self.api(self.category_add)),
                             web.post("/api/expense-categories/delete", self.api(self.category_delete)),
                             web.post("/api/chat", self.api(self.chat)),
                             web.get("/api/history", self.api(self.history)),
                             web.get("/api/pending", self.api(self.pending)),
                             web.get("/api/key", self.api(self.new_key)),
                             web.get("/manifest.webmanifest", self.manifest),
                             web.get(r"/icon-{size:\d+}.png", self.icon),
                             web.get("/apple-touch-icon.png", self.touch_icon),
                             web.get("/apple-touch-icon-precomposed.png", self.touch_icon)])
        self.home = getattr(bot, "home", None) or home.Home(bot)
        self.runner: web.AppRunner | None = None

    def authorized(self, request) -> bool:
        if init_data := request.headers.get("X-Init-Data"):  # opened inside Telegram
            owner = self.config.owner_id
            return bool(owner) and check_init_data(init_data, self.config.telegram_token) == owner
        secret = self.bot.link_secret()  # a signed link, e.g. from /talk in Teams or a browser
        return bool(secret) and check_key(request.headers.get("X-Key", ""), secret, self.bot.home_chat)

    def api(self, handler):
        """Only the owner gets an answer; errors come back as JSON for the panel to show."""
        async def wrapped(request):
            if not self.authorized(request):
                return web.json_response({"error": "No permitido. Abrí el panel desde Telegram (/panel)."},
                                         status=403)
            try:
                return await handler(request)
            except Exception as e:
                log.exception("Panel request failed: %s", request.path)
                return web.json_response({"error": str(e) or type(e).__name__}, status=500)
        return wrapped

    @staticmethod
    async def body(request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------ home panel
    async def home_page(self, request):
        html = (HOME.read_text(encoding="utf-8").replace("{{APP_NAME}}", self.config.assistant_name)
                .replace("{{ICON_V}}", ICON_V))
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def manifest(self, request):
        """Lets the phone install the panel as an app ("Add to Home Screen").
        No start_url: the app opens the address it was installed from, link key included."""
        name = self.config.assistant_name
        return web.json_response({
            "name": name, "short_name": name, "display": "standalone", "scope": "/",
            "background_color": "#4F9BE0", "theme_color": "#4F9BE0",
            "icons": [{"src": f"/icon-{s}.png?v={ICON_V}", "sizes": f"{s}x{s}", "type": "image/png"}
                      for s in (192, 512)]},
            content_type="application/manifest+json")

    async def icon(self, request):
        if request.match_info["size"] not in ("180", "192", "512"):
            return web.Response(status=404)
        return web.FileResponse(HOME.with_name(f"icon-{request.match_info['size']}.png"),
                                headers={"Cache-Control": "no-cache"})

    async def touch_icon(self, request):
        """Where iPhones look for the icon when a page doesn't say."""
        return web.FileResponse(HOME.with_name("icon-180.png"), headers={"Cache-Control": "no-cache"})

    async def history(self, request):
        before = request.query.get("before", "")
        return web.json_response({"messages": self.home.history(
            int(request.query.get("limit", "50") or 50), int(before) if before.isdigit() else None)})

    async def pending(self, request):
        return web.json_response({"pending": self.home.pending()})

    async def new_key(self, request):
        """A fresh 30-day link key each visit, so the installed app keeps working."""
        secret = self.bot.link_secret()
        return web.json_response({"key": make_key(secret, self.bot.home_chat) if secret else ""})

    async def home_summary(self, request):
        return web.json_response(await self.home.summary())

    async def home_action(self, request):
        b = await self.body(request)
        result = await self.home.act(str(b.get("kind", "")), int(b.get("id") or 0), str(b.get("op", "")))
        return web.json_response(result)

    async def task_toggle(self, request):
        done = self.home.toggle_task(int(request.match_info["id"]))
        return web.json_response({"done": done})

    async def mail(self, request):
        if request.query.get("refresh"):
            await self.home.refresh_mail(force=request.query.get("refresh") == "force")
        return web.json_response({**self.home.mail_counts(), "mails": self.home.mail_list()})

    async def mail_archive(self, request):
        ids = [str(i) for i in (await self.body(request)).get("ids", [])][:500]
        return web.json_response({"archived": await self.home.archive(ids)})

    async def shipments(self, request):
        return web.json_response({"shipments": self.home.shipments()})

    async def shipment_update(self, request):
        b = await self.body(request)
        ok = self.home.shipment_set(int(request.match_info["id"]),
                                    notify=b.get("notify") if "notify" in b else None,
                                    received=b.get("received") if "received" in b else None)
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def project(self, request):
        p = self.home.project(int(request.match_info["id"]))
        return web.json_response(p or {"error": "Ese proyecto no existe."}, status=200 if p else 404)

    async def project_add(self, request):
        b = await self.body(request)
        text = str(b.get("text", "")).strip()[:200]
        ok = bool(text) and self.home.add_item(int(request.match_info["id"]), str(b.get("list") or "tareas"),
                                               text, str(b.get("who", ""))[:60])
        return web.json_response({"ok": ok}, status=200 if ok else 400)

    async def item_update(self, request):
        b = await self.body(request)
        ok = self.home.update_item(int(request.match_info["id"]),
                                   text=str(b["text"]) if "text" in b else None,
                                   who=str(b["who"]) if "who" in b else None)
        return web.json_response({"ok": ok}, status=200 if ok else 400)

    async def item_delete(self, request):
        ok = self.home.delete_item(int(request.match_info["id"]))
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def project_list(self, request):
        return web.json_response({"projects": self.home.projects()})

    async def project_create(self, request):
        title = str((await self.body(request)).get("title", "")).strip()
        if not title:
            return web.json_response({"error": "Poné un título."}, status=400)
        return web.json_response({"id": self.home.create_project(title)})

    async def project_rename(self, request):
        ok = self.home.rename_project(int(request.match_info["id"]),
                                      str((await self.body(request)).get("title", "")))
        return web.json_response({"ok": ok}, status=200 if ok else 400)

    async def project_delete(self, request):
        ok = self.home.delete_project(int(request.match_info["id"]))
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def expenses(self, request):
        return web.json_response(self.home.expenses_month(request.query.get("month")))

    async def expense_add(self, request):
        b = await self.body(request)
        eid = self.home.add_expense(b.get("amount"), str(b.get("category", "")), str(b.get("description", "")))
        if eid is None:
            return web.json_response({"error": "Poné un monto válido, por ejemplo 15000."}, status=400)
        return web.json_response({"id": eid})

    async def expense_delete(self, request):
        ok = self.home.delete_expense(int(request.match_info["id"]))
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def category_add(self, request):
        name = self.home.add_expense_category(str((await self.body(request)).get("name", "")))
        if not name:
            return web.json_response({"error": "Escribí un nombre para la categoría."}, status=400)
        return web.json_response({"name": name, "categories": self.home.expense_categories()})

    async def category_delete(self, request):
        ok = self.home.delete_expense_category(str((await self.body(request)).get("name", "")))
        return web.json_response({"ok": ok, "categories": self.home.expense_categories()},
                                 status=200 if ok else 404)

    async def item_toggle(self, request):
        return web.json_response({"ok": self.home.toggle_item(int(request.match_info["id"]))})

    async def chat(self, request):
        text = str((await self.body(request)).get("text", "")).strip()[:4000]
        if not text:
            return web.json_response({"error": "Mensaje vacío."}, status=400)
        reply = await self.bot.agent.handle(self.bot.home_chat, text)
        if reply.files or reply.pending_ids:  # documents and approval buttons also go to the chat app
            try:
                await self.bot.deliver(reply, text=False)
            except Exception:
                log.exception("Could not send files/approvals to the chat app")
        return web.json_response({"reply": reply.text, "pending": len(reply.pending_ids)})

    # ------------------------------------------------------- documents
    def file_link(self, name: str, data: bytes) -> str:
        """A private, expiring link to a document (Teams bots can't attach files directly)."""
        token = secrets.token_urlsafe(24)
        self.bot.db.execute("DELETE FROM kv WHERE key LIKE 'file:%' AND json_extract(value, '$.expires') < ?",
                            (time.time(),))  # old links
        self.bot.db.set(f"file:{token}", {"name": name, "data": base64.b64encode(data).decode(),
                                          "expires": time.time() + FILE_DAYS * 86400})
        return f"{self.config.web_url}/files/{token}/{quote(name)}"

    async def download(self, request):
        key = f"file:{request.match_info['token']}"
        f = self.bot.db.get(key)
        if not f or f["expires"] < time.time():
            return web.Response(status=404, text="This link has expired.")
        return web.Response(body=base64.b64decode(f["data"]), headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(f['name'])}"})

    # ----------------------------------------------------------- Teams
    async def teams_message(self, request):
        if not self.bot.teams:
            return web.Response(status=404)
        return await self.bot.teams.handle(request)

    async def teams_package(self, request):
        from . import teams
        try:
            data = teams.app_package(self.config)
        except RuntimeError as e:
            return web.Response(status=404, text=str(e))
        return web.Response(body=data, headers={
            "Content-Type": "application/zip",
            "Content-Disposition": f"attachment; filename={self.config.assistant_name}-teams.zip"})

    async def privacy(self, request):
        if PRIVACY.exists():
            return web.FileResponse(PRIVACY)
        return web.Response(text="This assistant is private to its owner. No data is shared or sold.")

    async def page(self, request):
        if not self.config.voice_enabled:
            raise web.HTTPFound("/home" + (f"?{request.query_string}" if request.query_string else ""))
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def talk(self, request):
        if not self.config.voice_enabled:
            return web.json_response({"error": "Los audios están apagados."}, status=404)
        if not self.authorized(request):
            return web.json_response({"error": "Not allowed. Open this page from Telegram or "
                                               "the /talk link."}, status=403)
        audio = await request.read()
        if not audio:
            return web.json_response({"error": "No llegó ningún audio."}, status=400)
        kind = request.content_type.split("/")[-1]
        t0 = time.monotonic()
        try:
            heard = await voice.transcribe(self.config, audio, f"talk.{EXTENSIONS.get(kind, 'webm')}")
        except Exception as e:
            log.exception("Transcription failed")
            return web.json_response({"error": f"No pude escuchar: {e}"}, status=502)
        if not heard:
            return web.json_response({"heard": "", "reply": "", "audio": None})
        t1 = time.monotonic()
        chat_id = self.bot.home_chat  # the same memory as the chat apps
        try:
            reply = await self.bot.agent.handle(chat_id, heard, spoken=True)
        except Exception as e:
            log.exception("Agent error")
            return web.json_response({"heard": heard, "error": f"Algo salió mal: {e}"},
                                     status=500)
        t2 = time.monotonic()
        if reply.files or reply.pending_ids:  # documents and approval buttons go to the chat app
            try:
                await self.bot.deliver(reply, text=False)
            except Exception:
                log.exception("Could not send files/approvals to the chat app")
        audio_b64 = None
        try:
            mp3 = await voice.speak(self.config, reply.text, voice=self.bot.db.get("tts_voice"),
                                    style=self.bot.db.get("tts_style"), fmt="mp3")
            audio_b64 = base64.b64encode(mp3).decode()
        except Exception:
            log.exception("Text-to-speech failed")
        log.info("timing (web): listening %.1fs, thinking %.1fs, speech %.1fs",
                 t1 - t0, t2 - t1, time.monotonic() - t2)
        return web.json_response({"heard": heard, "reply": reply.text, "audio": audio_b64,
                                  "pending": len(reply.pending_ids), "files": len(reply.files)})

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", self.config.port).start()
        log.info("Voice page listening on port %s (%s)", self.config.port, self.config.web_url or "no public URL")

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()
