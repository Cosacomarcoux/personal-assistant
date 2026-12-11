"""The data behind the home panel (/home), opened from Telegram.

What to resolve today (approvals, gift ideas, bills, mail clean-up), today's agenda,
tasks, birthdays, expenses, the inbox sorted by Claude, shipments built from mail,
and projects. Every write here is an explicit tap by the owner in the panel.
"""
import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from . import google_auth
from .skills import admin as cats
from .skills import projects as proj
from .skills.base import ToolContext
from .skills.people import days_until_birthday

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_triage (
    id TEXT PRIMARY KEY, sender TEXT, subject TEXT, snippet TEXT, received TEXT,
    category TEXT, why TEXT DEFAULT '', action TEXT DEFAULT '', warn INTEGER DEFAULT 0,
    archived INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS shipments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT, supplier TEXT DEFAULT '',
    courier TEXT DEFAULT '', code TEXT DEFAULT '', step INTEGER DEFAULT 0, eta TEXT DEFAULT '',
    events TEXT DEFAULT '[]', notify INTEGER DEFAULT 1, received INTEGER DEFAULT 0, updated TEXT
);
"""
STEPS = ["Compra confirmada", "Despachado", "En centro de distribución", "En camino", "Entregado"]
CATEGORIES = ["imp", "env", "promo", "spam", "otros"]
DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]
MAIL_EVERY = timedelta(minutes=10)  # don't re-read the inbox more often than this
WEATHER_EVERY = 30 * 60
TEAM_EVERY = 6 * 3600  # how often to re-read players' birthdays from the gym system
SQUADS_FILE = Path(__file__).with_name("selecciones.json")  # fixture checked by hand
SQUADS_EVERY = 24 * 3600  # look the fixture up on the web at most once a day
SQUADS = {"leonas": "Leonas", "leones": "Leones", "river": "River", "boca": "Boca"}
GIFT_DAYS = 5  # remind to buy a present this many days before a birthday
CLASSIFY_BATCH = 25

CLASSIFY_PROMPT = """You sort the user's inbox. For each email return one JSON object:
{"id": "...", "category": "imp|env|promo|spam|otros", "why": "...", "action": "...",
 "warn": false, "shipment": null}
- imp: needs the user (a person or business writing to them, invoices, bookings, club or school news).
- env: shipping/delivery updates (couriers like Andreani, OCA, Correo Argentino, Mercado Libre
  shipping, or a supplier saying an order was sent). Fill "shipment":
  {"item": what was bought (short), "supplier": who sold it, "courier": "...",
   "code": tracking number or "", "step": 0-4 (0 order confirmed, 1 dispatched,
   2 at a distribution centre, 3 out for delivery / on its way, 4 delivered),
   "eta": expected arrival in short Spanish (e.g. "Llega el martes 8") or "", "event": one short
   Spanish line on what happened (place if known)}.
- promo: newsletters, offers, discounts, marketing, even from known companies.
- spam: unsolicited junk or scams. Set "warn": true for phishing/scams (asks for data or
  payments, fake prizes, fake account suspensions).
- otros: everything else (notifications, receipts that need nothing).
"why": one short line in Rioplatense Spanish (max 90 characters) saying what it is and, when
useful, what you suggest ("Trae 6 fechas de partido. ¿Las agendo?").
"action": for imp only, a 1-3 word Spanish button label for the suggested next step
("Responder", "Agendar fechas", "Cargar gasto"), else "".
Answer with the JSON array only, no other text."""

SQUADS_PROMPT = """You keep the fixture of the user's teams:
- "leonas" and "leones": Argentina's women's and men's national field hockey teams (FIH Pro League,
  World Cup, Pan American Games, friendlies...).
- "river" and "boca": the first football teams of River Plate and Boca Juniors (Liga Profesional,
  Copa Libertadores, Copa Argentina, Trofeo de Campeones, Supercopa, summer friendlies...).
Use web_search (Argentine sports media, FIH, the Argentine hockey federation, the clubs) to find the
next matches of each team from today on: at most the next 6 per team, within the next 8 months.
Return one JSON object per match:
{"team": "leonas|leones|river|boca", "date": "YYYY-MM-DD", "time": "HH:MM" (kick-off in Argentina
 time, "" if not announced), "rival": opponent in Spanish, "tournament": short name,
 "place": "city, country" (or stadium), "tv": channels or streaming that show it in Argentina
 ("" if unknown)}.
Only facts you read in the search results; leave a field "" when unsure, and leave a team out when
it has no match announced. Times must be Argentina time (UTC-3): convert if the source gives
another time zone.
Answer with the JSON array only, no other text."""


def day_label(d: date) -> str:
    return f"{DAYS[d.weekday()]} {d.day}"


def short_date(d: date) -> str:
    return f"{DAYS[d.weekday()][:3]} {d.day} {MONTHS[d.month - 1][:3]}"


def parse_json_array(text: str) -> list:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return []
    return [x for x in data if isinstance(x, dict)]


def clean_match(m: dict, today: date) -> dict | None:
    """A match from the web search, only if every field makes sense (it is only shown, never acted on)."""
    if str(m.get("team", "")).lower() not in SQUADS:
        return None
    try:
        d = date.fromisoformat(str(m.get("date", "")))
    except ValueError:
        return None
    if d < today or d > today + timedelta(days=366):
        return None
    t = str(m.get("time") or "")
    if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        t = ""
    rival = str(m.get("rival") or "").strip()[:40]
    if not rival:
        return None
    return {"team": str(m["team"]).lower(), "date": d.isoformat(), "time": t, "rival": rival,
            "tournament": str(m.get("tournament") or "").strip()[:40],
            "place": str(m.get("place") or "").strip()[:60], "tv": str(m.get("tv") or "").strip()[:60]}


class Home:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.config = bot.config
        self.db.executescript(SCHEMA)
        self._mail_lock = asyncio.Lock()

    # ------------------------------------------------------------ helpers
    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.config.timezone)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def has(self, table: str) -> bool:
        return bool(self.db.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)))

    def google_on(self) -> bool:
        return bool(self.db.get(google_auth.TOKEN_KEY)) and "google" in self.config.enabled_skills

    def ctx(self) -> ToolContext:
        return ToolContext(db=self.db, config=self.config, chat_id=self.bot.home_chat)

    def note(self, text: str) -> None:
        """So the assistant knows what was done in the panel (as an app record, not its words)."""
        self.db.add_event(self.bot.home_chat, text)

    def money(self, amount: float) -> str:
        return f"$ {amount:,.0f}".replace(",", ".")

    # --------------------------------------------------------- summary
    async def summary(self) -> dict:
        now = self.now()
        agenda, weather, team = await asyncio.gather(asyncio.to_thread(self.agenda), self.weather(),
                                                     self.team_birthdays())
        mail = self.mail_counts()
        return {
            "name": self.config.owner_name,
            "assistant": self.config.assistant_name,
            "now": now.isoformat(),
            "date_label": f"{DAYS[now.weekday()].capitalize()} {now.day} de {MONTHS[now.month - 1]}",
            "weather": weather,
            "place": self.config.weather_place,
            "actions": self.actions(mail),
            "agenda": agenda,
            "tasks": self.tasks(),
            "birthdays": self.birthdays(),
            "team_birthdays": team,
            "squads": self.squads(),
            "expenses": self.expenses(),
            "shipments": [s for s in self.shipments() if not s["received"]][:3],
            "mail": mail,
            "projects": self.projects(),
            "last_message": self.last_message(),
        }

    def agenda(self) -> list[dict]:
        if not self.google_on():
            return []
        from .skills.google_workspace import calendar_list_events
        start = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            events = calendar_list_events({"start": start.isoformat(),
                                           "end": (start + timedelta(days=1)).isoformat()}, self.ctx())
        except Exception:
            log.exception("Could not read today's calendar")
            return []
        from .skills.google_workspace import find_clashes
        events = events if isinstance(events, list) else []
        clashing = {i for c in find_clashes(events) for i in c["ids"]}
        out = []
        for e in events:
            if "title" not in e:
                continue
            start_s = e["start"] or ""
            out.append({"time": start_s[11:16] if "T" in start_s else "Todo el día", "title": e["title"],
                        "clash": e.get("id") in clashing})
        return out[:6]

    def tasks(self) -> list[dict]:
        if not self.has("tasks"):
            return []
        return [{"id": r["id"], "title": r["title"], "done": bool(r["done"])} for r in self.db.query(
            "SELECT id, title, done FROM tasks WHERE done=0 ORDER BY due IS NULL, due, id LIMIT 12")]

    def upcoming_birthdays(self, within: int) -> list[dict]:
        if not self.has("contacts"):
            return []
        today = self.now().date()
        out = []
        for c in self.db.query("SELECT id, name, relation, birthday FROM contacts "
                               "WHERE birthday IS NOT NULL AND birthday != ''"):
            days = days_until_birthday(c["birthday"], today)
            if days is not None and days <= within:
                d = today + timedelta(days=days)
                out.append({"id": c["id"], "name": c["name"], "relation": c["relation"] or "",
                            "days": days, "date": d.isoformat(),
                            "label": "Hoy" if days == 0 else ("Mañana" if days == 1 else day_label(d))})
        return sorted(out, key=lambda b: b["days"])

    def birthdays(self) -> list[dict]:
        return self.upcoming_birthdays(30)[:3]

    def expenses(self) -> dict | None:
        if not self.has("expenses"):
            return None
        now = self.now()
        rows = self.db.query("SELECT category, SUM(amount) AS total FROM expenses WHERE day LIKE ? "
                             "GROUP BY category ORDER BY total DESC", (now.strftime("%Y-%m") + "%",))
        total = sum(r["total"] or 0 for r in rows)
        top = rows[:4]
        biggest = max([r["total"] or 0 for r in top] or [1]) or 1
        return {"month": MONTHS[now.month - 1], "total": self.money(total),
                "by": [{"name": (r["category"] or "Otros").capitalize(), "amount": self.money(r["total"] or 0),
                        "pct": round(100 * (r["total"] or 0) / biggest)} for r in top]}

    def expenses_month(self, month: str | None = None) -> dict:
        """One month of expenses for the Gastos tab."""
        if not self.has("expenses"):
            return {"enabled": False}
        now = self.now()
        try:
            y, m = map(int, (month or "").split("-"))
            date(y, m, 1)
        except ValueError:
            y, m = now.year, now.month
        key = f"{y:04d}-{m:02d}"
        rows = self.db.query("SELECT id, day, amount, category, description FROM expenses WHERE day LIKE ? "
                             "ORDER BY day DESC, id DESC", (key + "%",))
        sums: dict[str, float] = {}
        for r in rows:
            cat = (r["category"] or "otros").strip().lower() or "otros"
            sums[cat] = sums.get(cat, 0) + (r["amount"] or 0)
        total = sum(sums.values())
        biggest = max(sums.values() or [1]) or 1
        items = []
        for r in rows:
            try:
                label = short_date(date.fromisoformat(r["day"][:10]))
            except (TypeError, ValueError):
                label = r["day"] or ""
            items.append({"id": r["id"], "day": label, "amount": self.money(r["amount"] or 0),
                          "category": (r["category"] or "otros").capitalize(), "description": r["description"] or ""})
        prev = f"{y - 1:04d}-12" if m == 1 else f"{y:04d}-{m - 1:02d}"
        nxt = f"{y + 1:04d}-01" if m == 12 else f"{y:04d}-{m + 1:02d}"
        cats = self.expense_categories()
        return {"enabled": True, "month": key, "label": f"{MONTHS[m - 1].capitalize()} {y}",
                "total": self.money(total), "count": len(rows),
                "by": [{"name": c.capitalize(), "amount": self.money(v), "pct": round(100 * v / biggest)}
                       for c, v in sorted(sums.items(), key=lambda kv: -kv[1])],
                "items": items, "prev": prev, "next": nxt if nxt <= now.strftime("%Y-%m") else None,
                "categories": cats, "currency": self.config.currency}

    @staticmethod
    def parse_amount(value) -> float | None:
        """'15.000', '15000', '1.250,50' or 1250.5 -> a number."""
        if isinstance(value, (int, float)):
            return float(value) if value > 0 else None
        s = re.sub(r"[^\d.,]", "", str(value or ""))
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        elif s.count(".") > 1 or (s.count(".") == 1 and len(s.split(".")[1]) == 3):
            s = s.replace(".", "")  # dots as thousands separators
        try:
            n = float(s)
        except ValueError:
            return None
        return n if n > 0 else None

    def add_expense(self, amount, category: str = "", description: str = "") -> int | None:
        if not self.has("expenses"):
            return None
        n = self.parse_amount(amount)
        if n is None:
            return None
        if self.has("expense_categories"):
            cat = cats.clean_category(self.db, category)
            cats.add_category(self.db, cat)
        else:
            cat = (category or "otros").strip().lower()[:40] or "otros"
        eid = self.db.execute("INSERT INTO expenses(day, amount, currency, category, description) VALUES(?,?,?,?,?)",
                              (self.now().date().isoformat(), n, self.config.currency, cat, description.strip()[:120]))
        self.note(f"💸 Gasto anotado desde el panel: {self.money(n)} en {cat}"
                  + (f" ({description.strip()[:60]})" if description.strip() else "") + ".")
        return eid

    def expense_categories(self) -> list[str]:
        if not self.has("expense_categories"):
            return []
        return [c.capitalize() for c in cats.category_names(self.db)]

    def add_expense_category(self, name: str) -> str | None:
        if not self.has("expense_categories"):
            return None
        added = cats.add_category(self.db, name)
        return added.capitalize() if added else None

    def delete_expense_category(self, name: str) -> bool:
        """Takes it off the list; expenses already in it keep their category."""
        if not self.has("expense_categories"):
            return False
        name = cats.clean_category(self.db, name)
        if name == "otros" or name not in cats.category_names(self.db):
            return False
        self.db.execute("DELETE FROM expense_categories WHERE name=?", (name,))
        return True

    def delete_expense(self, eid: int) -> bool:
        if not self.has("expenses"):
            return False
        rows = self.db.query("SELECT amount, category FROM expenses WHERE id=?", (eid,))
        if not rows:
            return False
        self.db.execute("DELETE FROM expenses WHERE id=?", (eid,))
        self.note(f"🗑 Gasto de {self.money(rows[0]['amount'] or 0)} en {rows[0]['category']} borrado desde el panel.")
        return True

    def projects(self) -> list[dict]:
        rows = self.db.query("SELECT id, title, date FROM projects WHERE closed=0 ORDER BY id DESC")
        for r in rows:
            r["done"], r["total"] = proj.progress(self.db, r["id"])
        return rows

    def last_message(self) -> dict | None:
        rows = self.db.query("SELECT content, created_at FROM messages WHERE chat_id=? AND role='assistant' "
                             "AND content NOT LIKE '(Desde el panel:%' AND content NOT LIKE '(Tarea #%' "
                             "ORDER BY id DESC LIMIT 1", (self.bot.home_chat,))
        if not rows:
            return None
        try:
            when = datetime.fromisoformat(rows[0]["created_at"]).replace(tzinfo=timezone.utc).astimezone(self.tz)
            label = when.strftime("%H:%M") if when.date() == self.now().date() else short_date(when.date())
        except (TypeError, ValueError):
            label = ""
        return {"text": rows[0]["content"][:400], "time": label}

    async def weather(self) -> dict | None:
        cached = self.db.get("weather")
        if cached and self.now().timestamp() - cached["at"] < WEATHER_EVERY:
            return cached
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get("https://api.open-meteo.com/v1/forecast", params={
                    "latitude": self.config.weather_lat, "longitude": self.config.weather_lon,
                    "current": "temperature_2m,weather_code,is_day", "timezone": "auto"})
                cur = r.json()["current"]
            data = {"at": self.now().timestamp(), "temp": round(cur["temperature_2m"]),
                    "code": cur["weather_code"], "is_day": cur.get("is_day", 1)}
            self.db.set("weather", data)
            return data
        except Exception:
            log.info("Weather not available right now")
            return cached

    async def team_birthdays(self, within: int = 14) -> dict | None:
        """Upcoming birthdays of the gym's players, read from the HockeyVivo system."""
        cfg = self.config
        if not cfg.hockeyvivo_key:
            return None
        cached = self.db.get("team_birthdays")
        rows, ok = (cached or {}).get("rows"), True
        if not cached or self.now().timestamp() - cached["at"] >= TEAM_EVERY:
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    r = await client.get(cfg.hockeyvivo_url.rstrip("/") + "/externo/cumpleanos",
                                         headers={"X-Jarvis-Key": cfg.hockeyvivo_key})
                    r.raise_for_status()
                    today = self.now().date()
                    rows = [{"name": p["nombre"], "day": p["dia"], "status": p.get("estado") or "",
                             "born": (today + timedelta(days=p["dias_para_cumple"])).year - p["cumple"]
                             if isinstance(p.get("cumple"), int) else None}
                            for p in r.json() if p.get("nombre") and p.get("dia")]
                self.db.set("team_birthdays", {"at": self.now().timestamp(), "rows": rows})
            except Exception as e:
                log.info("Gym birthdays not available right now: %s", e)
                ok = False
        today = self.now().date()
        out = []
        for p in rows or []:
            days = days_until_birthday(p["day"], today)
            if days is None or days > within:
                continue
            d = today + timedelta(days=days)
            out.append({"name": p["name"], "days": days, "status": p["status"],
                        "turns": d.year - p["born"] if p.get("born") else None,
                        "label": "Hoy" if days == 0 else ("Mañana" if days == 1 else day_label(d))})
        out.sort(key=lambda b: (b["days"], b["name"]))
        return {"items": out, "within": within, "ok": ok or rows is not None}

    # ------------------------------- Leonas, Leones, River and Boca: next matches
    def squad_matches(self) -> list[dict]:
        """The checked-by-hand season fixture, updated with what the daily web search found."""
        try:
            base = json.loads(SQUADS_FILE.read_text(encoding="utf-8")).get("matches", [])
        except (OSError, ValueError):
            base = []
        found = (self.db.get("squads_found") or {}).get("matches") or []
        merged = {(m["team"], m["date"]): m for m in base}
        for m in found:  # newer news wins for the same team and day (times, TV, a moved match)
            key = (m["team"], m["date"])
            merged[key] = {**merged.get(key, {}), **{k: v for k, v in m.items() if v}}
        return sorted(merged.values(), key=lambda m: (m["date"], m.get("time") or "99:99"))

    def squads(self, per_team: int = 4) -> dict | None:
        """Upcoming matches of the user's teams (Leonas, Leones, River, Boca): tournament, where to watch."""
        if not self.config.squads_on:
            return None
        now = self.now()
        today = now.date()
        teams, matches = [], self.squad_matches()
        for key, name in SQUADS.items():
            items = []
            for m in matches:
                if m["team"] != key:
                    continue
                d = date.fromisoformat(m["date"])
                if d < today:
                    continue
                if d == today and m.get("time"):
                    hh, mm = map(int, m["time"].split(":"))
                    if now.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(hours=2) < now:
                        continue  # over by now
                when = "Hoy" if d == today else ("Mañana" if d == today + timedelta(days=1) else short_date(d))
                items.append({"when": when, "time": m.get("time") or "", "rival": m.get("rival", ""),
                              "tournament": m.get("tournament", ""), "place": m.get("place", ""),
                              "tv": m.get("tv", ""), "today": d == today})
                if len(items) >= per_team:
                    break
            teams.append({"key": key, "name": name, "items": items})
        found = self.db.get("squads_found") or {}
        return {"teams": teams, "checked": found.get("checked") or ""}

    async def refresh_squads(self, force: bool = False) -> bool:
        """Once a day, look the fixture up on the web (Claude + web search) and keep what is valid."""
        cfg = self.config
        if not (cfg.squads_on and cfg.squads_search) or (not cfg.anthropic_api_key and not force):
            return False
        last = self.db.get("squads_found") or {}
        if not force and self.now().timestamp() - (last.get("at") or 0) < SQUADS_EVERY:
            return False
        today = self.now().date()
        messages = [{"role": "user", "content": f"Today is {today.isoformat()}. Return the fixture."}]
        text = ""
        try:
            for _ in range(3):  # the web search may pause a long turn; let it go on
                resp = await self.bot.agent.client.messages.create(
                    model=cfg.model, max_tokens=6000, system=SQUADS_PROMPT, messages=messages,
                    tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}])
                text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
                if resp.stop_reason != "pause_turn":
                    break
                messages = messages + [{"role": "assistant", "content": resp.content}]
        except Exception as e:
            log.info("Could not look the teams' fixture up: %s", e)
            self.db.set("squads_found", {**last, "at": self.now().timestamp()})  # try again tomorrow
            return False
        matches = [m for m in (clean_match(x, today) for x in parse_json_array(text)) if m]
        if matches:
            self.db.set("squads_found", {"at": self.now().timestamp(), "checked": short_date(today),
                                         "matches": matches})
        else:
            self.db.set("squads_found", {**last, "at": self.now().timestamp()})
        return bool(matches)

    # ----------------------------------------------- things to resolve
    def bills_due(self) -> list[dict]:
        if not self.has("bills"):
            return []
        today = self.now().date()
        out = []
        for b in self.db.query("SELECT * FROM bills WHERE day_of_month IS NOT NULL"):
            try:
                due = today.replace(day=int(b["day_of_month"]))
            except ValueError:
                continue
            if due < today:
                continue
            days = (due - today).days
            if days <= 3 and not self.db.get(f"bill:{b['id']}:{due:%Y-%m}"):
                out.append({**b, "due": due, "days": days})
        return out

    def actions(self, mail: dict) -> list[dict]:
        out = []
        for p in self.db.query("SELECT id, summary FROM pending_actions WHERE status='pending' "
                               "ORDER BY id DESC LIMIT 5"):
            lines = re.sub(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(:\d{2})?", r"\1 \2", p["summary"] or "").split("\n")
            out.append({"kind": "approval", "id": p["id"], "tag": "Necesita tu aprobación",
                        "title": lines[0][:80], "detail": " ".join(lines[1:3])[:160],
                        "primary": "Aprobar", "secondary": "Rechazar", "icon": "check"})
        year = self.now().year
        tomorrow = self.now().date() + timedelta(days=1)
        for b in self.upcoming_birthdays(21):
            if b["days"] < 2 or self.db.get(f"gift:{b['id']}:{year}"):
                continue
            when = max(date.fromisoformat(b["date"]) - timedelta(days=GIFT_DAYS), tomorrow)
            out.append({"kind": "gift", "id": b["id"], "tag": f"Idea de {self.config.assistant_name}",
                        "title": f"Cumple de {b['name']}: {b['label']}",
                        "detail": f"¿Te recuerdo comprar el regalo el {day_label(when)}?",
                        "primary": "Sí, recordame", "secondary": "No hace falta", "icon": "gift"})
        for b in self.bills_due():
            out.append({"kind": "bill", "id": b["id"], "tag": "",
                        "title": b["name"],
                        "detail": ("Vence hoy" if b["days"] == 0 else f"Vence el {day_label(b['due'])}")
                                  + (f" · {self.money(b['amount'])}" if b.get("amount") else ""),
                        "primary": "Ya pagué", "secondary": "Recordame mañana", "icon": "wallet"})
        clean = mail["counts"]["promo"] + mail["counts"]["spam"]
        if clean and not self.db.get(f"mailcard:{mail['latest']}"):
            imp = mail["counts"]["imp"]
            out.append({"kind": "mail", "id": 0, "tag": "",
                        "title": "Ordené tu correo",
                        "detail": f"{mail['counts']['promo']} promociones y {mail['counts']['spam']} spam "
                                  f"listos para archivar." + (f" {imp} importantes te esperan." if imp else ""),
                        "primary": f"Archivar {clean}", "secondary": "Ver el correo", "icon": "inbox"})
        return out

    async def act(self, kind: str, ref: int, op: str) -> dict:
        """A tap on one of the 'to resolve' cards. op: 'yes' (primary) or 'no' (secondary)."""
        yes = op == "yes"
        if kind == "approval":
            return {"message": await self.bot.agent.resolve_action(ref, approve=yes)}
        if kind == "gift":
            rows = self.db.query("SELECT name, birthday FROM contacts WHERE id=?", (ref,))
            b = next((x for x in self.upcoming_birthdays(21) if x["id"] == ref), None)
            if not rows or not b:
                return {"message": "Ese cumpleaños ya no está."}
            self.db.set(f"gift:{ref}:{self.now().year}", "yes" if yes else "no")
            if not yes:
                return {"message": "Listo, no te lo recuerdo."}
            bday = date.fromisoformat(b["date"])
            when = max(bday - timedelta(days=GIFT_DAYS), self.now().date() + timedelta(days=1))
            due = datetime(when.year, when.month, when.day, 9, 0, tzinfo=self.tz)
            self.db.execute("INSERT INTO reminders(chat_id, text, due_at) VALUES(?,?,?)",
                            (self.bot.home_chat, f"Comprar el regalo para {rows[0]['name']} "
                                                 f"(cumple el {day_label(bday)})", due.isoformat()))
            self.note(f"⏰ Recordatorio creado desde el panel: comprar el regalo de {rows[0]['name']} "
                      f"el {day_label(when)} a las 9.")
            return {"message": f"Te lo recuerdo el {day_label(when)} a las 9."}
        if kind == "bill":
            rows = self.db.query("SELECT name FROM bills WHERE id=?", (ref,))
            b = next((x for x in self.bills_due() if x["id"] == ref), None)
            if not rows or not b:
                return {"message": "Esa cuenta ya no está pendiente."}
            if yes:
                self.db.set(f"bill:{ref}:{b['due']:%Y-%m}", "paid")
                self.note(f"💸 {rows[0]['name']} marcado como pagado desde el panel.")
                return {"message": "Anotado como pagado."}
            due = (self.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
            self.db.execute("INSERT INTO reminders(chat_id, text, due_at) VALUES(?,?,?)",
                            (self.bot.home_chat, f"Pagar {rows[0]['name']}", due.isoformat()))
            return {"message": "Te lo recuerdo mañana a las 9."}
        if kind == "mail":
            mail = self.mail_counts()
            self.db.set(f"mailcard:{mail['latest']}", "seen")
            if not yes:
                return {"message": ""}
            ids = [r["id"] for r in self.db.query(
                "SELECT id FROM mail_triage WHERE archived=0 AND category IN ('promo','spam')")]
            n = await self.archive(ids)
            return {"message": f"Archivé {n} mails."}
        return {"message": "No entendí esa acción."}

    def toggle_task(self, task_id: int) -> bool:
        rows = self.db.query("SELECT title, done FROM tasks WHERE id=?", (task_id,))
        if not rows:
            return False
        if rows[0]["done"]:
            self.db.execute("UPDATE tasks SET done=0 WHERE id=?", (task_id,))
            self.note(f"↩️ Tarea #{task_id} '{rows[0]['title']}' vuelta a abrir desde el panel.")
            return False
        self.bot.complete_task(task_id)
        return True

    # ------------------------------------------------------------ chat
    def history(self, limit: int = 50, before: int | None = None) -> list[dict]:
        """The conversation (the same memory as Telegram), oldest first."""
        sql = ("SELECT id, role, content, created_at FROM messages WHERE chat_id=? "
               "AND role IN ('user','assistant','event')")
        params: tuple = (self.bot.home_chat,)
        if before:
            sql += " AND id < ?"
            params += (before,)
        rows = self.db.query(sql + " ORDER BY id DESC LIMIT ?", params + (max(1, min(limit, 200)),))
        out = []
        for r in reversed(rows):
            try:
                when = datetime.fromisoformat(r["created_at"]).replace(tzinfo=timezone.utc).astimezone(self.tz)
            except (TypeError, ValueError):
                when = self.now()
            text = r["content"] or ""
            role = r["role"]
            if role == "event" or (role == "assistant" and (text.startswith("(Desde el panel:")
                                                             or text.startswith("(Tarea #"))):
                role = "note"
                text = text.strip("()").replace("Desde el panel: ", "")
            out.append({"id": r["id"], "role": role, "text": text[:6000], "time": when.strftime("%H:%M"),
                        "day": when.date().isoformat(),
                        "day_label": "Hoy" if when.date() == self.now().date() else
                        ("Ayer" if when.date() == self.now().date() - timedelta(days=1) else short_date(when.date()))})
        return out

    def pending(self) -> list[dict]:
        return [a for a in self.actions({"counts": {c: 0 for c in CATEGORIES}, "latest": 0})
                if a["kind"] == "approval"]

    # ------------------------------------------------------------ mail
    def mail_counts(self) -> dict:
        counts = {c: 0 for c in CATEGORIES}
        for r in self.db.query("SELECT category, COUNT(*) AS n FROM mail_triage WHERE archived=0 "
                               "GROUP BY category"):
            if r["category"] in counts:
                counts[r["category"]] = r["n"]
        latest = self.db.query("SELECT MAX(rowid) AS m FROM mail_triage")[0]["m"] or 0
        return {"connected": self.google_on(), "counts": counts, "latest": latest,
                "checked": self.db.get("mail_checked", "")}

    def mail_list(self) -> list[dict]:
        rows = self.db.query("SELECT id, sender, subject, snippet, received, category, why, action, warn "
                             "FROM mail_triage WHERE archived=0 ORDER BY received DESC")
        today = self.now().date()
        for r in rows:
            try:
                when = datetime.fromisoformat(r["received"]).astimezone(self.tz)
                r["time"] = (when.strftime("%H:%M") if when.date() == today else
                             "Ayer" if when.date() == today - timedelta(days=1) else short_date(when.date()))
            except (TypeError, ValueError):
                r["time"] = ""
            r["warn"] = bool(r["warn"])
        return rows

    def _gmail(self):
        from .skills.google_workspace import _svc
        return _svc(self.ctx(), "gmail", "v1")

    def _read_inbox(self) -> tuple[list[str], list[dict]]:
        """Ids in the inbox (last week) and the details of the ones not sorted yet."""
        svc = self._gmail()
        res = svc.users().messages().list(userId="me", q="in:inbox newer_than:7d", maxResults=50).execute()
        ids = [m["id"] for m in res.get("messages", [])]
        known = {r["id"] for r in self.db.query("SELECT id FROM mail_triage")}
        new = []
        for mid in ids:
            if mid in known:
                continue
            msg = svc.users().messages().get(userId="me", id=mid, format="metadata",
                                             metadataHeaders=["From", "Subject", "Date", "List-Unsubscribe"]).execute()
            h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
            try:
                received = parsedate_to_datetime(h.get("date", "")).astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError):
                received = datetime.now(timezone.utc).isoformat()
            sender = re.sub(r"\s*<[^>]+>", "", h.get("from", "")).strip().strip('"') or h.get("from", "")
            new.append({"id": mid, "from": sender, "subject": h.get("subject", "(sin asunto)"),
                        "snippet": msg.get("snippet", ""), "received": received,
                        "labels": [x for x in msg.get("labelIds", []) if x.startswith("CATEGORY_") or x == "SPAM"],
                        "unsubscribe": "list-unsubscribe" in h})
        return ids, new

    async def classify(self, mails: list[dict]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(mails), CLASSIFY_BATCH):
            batch = mails[i:i + CLASSIFY_BATCH]
            lines = "\n".join(json.dumps({k: m[k] for k in ("id", "from", "subject", "snippet", "labels",
                                                             "unsubscribe")}, ensure_ascii=False) for m in batch)
            try:
                resp = await self.bot.agent.client.messages.create(
                    model=self.config.model, max_tokens=4000, system=CLASSIFY_PROMPT,
                    messages=[{"role": "user", "content": f"Emails (one JSON per line):\n{lines}"}])
                text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
                for x in parse_json_array(text):
                    if x.get("id"):
                        out[str(x["id"])] = x
            except Exception:
                log.exception("Mail sorting failed")
        return out

    async def refresh_mail(self, force: bool = False) -> dict:
        if not self.google_on():
            return self.mail_counts()
        async with self._mail_lock:
            last = self.db.get("mail_refreshed_at")
            if not force and last and self.now().timestamp() - last < MAIL_EVERY.total_seconds():
                return self.mail_counts()
            ids, new = await asyncio.to_thread(self._read_inbox)
            sorted_ = await self.classify(new) if new else {}
            delivered = []
            for m in new:
                c = sorted_.get(m["id"], {})
                cat = c.get("category") if c.get("category") in CATEGORIES else "otros"
                self.db.execute(
                    "INSERT OR IGNORE INTO mail_triage(id, sender, subject, snippet, received, category, why, "
                    "action, warn) VALUES(?,?,?,?,?,?,?,?,?)",
                    (m["id"], m["from"], m["subject"], m["snippet"], m["received"], cat,
                     str(c.get("why") or "")[:140], str(c.get("action") or "")[:30] if cat == "imp" else "",
                     int(bool(c.get("warn")))))
                if cat == "env" and isinstance(c.get("shipment"), dict):
                    sid, arrived = self.upsert_shipment(c["shipment"], m["received"])
                    if arrived:
                        delivered.append(sid)
            if ids:  # archived elsewhere (Gmail itself) disappears from the panel too
                marks = ",".join("?" * len(ids))
                self.db.execute(f"UPDATE mail_triage SET archived=1 WHERE archived=0 AND id NOT IN ({marks})",
                                tuple(ids))
            else:
                self.db.execute("UPDATE mail_triage SET archived=1 WHERE archived=0")
            self.db.set("mail_refreshed_at", self.now().timestamp())
            self.db.set("mail_checked", self.now().strftime("%H:%M"))
        for sid in delivered:
            s = self.db.query("SELECT item, notify FROM shipments WHERE id=?", (sid,))
            if s and s[0]["notify"]:
                try:
                    await self.bot.notify(f"📦 Llegó: {s[0]['item']}")
                except Exception:
                    log.exception("Could not send the delivery notice")
        return self.mail_counts()

    async def archive(self, ids: list[str]) -> int:
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        ids = [r["id"] for r in self.db.query(
            f"SELECT id FROM mail_triage WHERE archived=0 AND id IN ({marks})", tuple(ids))]
        if not ids:
            return 0

        def run():
            svc = self._gmail()
            for i in range(0, len(ids), 500):  # Gmail's batch limit
                svc.users().messages().batchModify(userId="me", body={
                    "ids": ids[i:i + 500], "removeLabelIds": ["INBOX"]}).execute()
        await asyncio.to_thread(run)
        marks = ",".join("?" * len(ids))
        self.db.execute(f"UPDATE mail_triage SET archived=1 WHERE id IN ({marks})", tuple(ids))
        self.note(f"🗄 {len(ids)} mail(s) archivados desde el panel (siguen en Gmail, en Todos los correos).")
        return len(ids)

    # ------------------------------------------------------- shipments
    def upsert_shipment(self, s: dict, received: str) -> tuple[int, bool]:
        """A shipping email moves its shipment forward. Returns (id, just delivered)."""
        item = str(s.get("item") or "Envío").strip()[:80]
        code = re.sub(r"\s+", "", str(s.get("code") or ""))[:40]
        try:
            step = max(0, min(4, int(s.get("step") or 0)))
        except (TypeError, ValueError):
            step = 0
        rows = self.db.query("SELECT * FROM shipments WHERE code=? AND code!=''", (code,)) if code else []
        if not rows:
            rows = self.db.query("SELECT * FROM shipments WHERE item=? COLLATE NOCASE AND received=0", (item,))
        try:
            when = datetime.fromisoformat(received).astimezone(self.tz)
            when_label = f"{short_date(when.date())}, {when:%H:%M}"
        except (TypeError, ValueError):
            when_label = ""
        event = {"step": step, "text": str(s.get("event") or STEPS[step])[:120], "when": when_label}
        stamp = self.now().isoformat()
        if not rows:
            sid = self.db.execute(
                "INSERT INTO shipments(item, supplier, courier, code, step, eta, events, updated) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (item, str(s.get("supplier") or "")[:80], str(s.get("courier") or "")[:60], code, step,
                 str(s.get("eta") or "")[:60], json.dumps([event], ensure_ascii=False), stamp))
            return sid, step == 4
        cur = rows[0]
        events = json.loads(cur["events"] or "[]")
        if not any(e.get("text") == event["text"] for e in events):
            events.append(event)
        new_step = max(cur["step"], step)
        self.db.execute(
            "UPDATE shipments SET step=?, eta=?, events=?, code=?, courier=?, supplier=?, updated=? WHERE id=?",
            (new_step, str(s.get("eta") or "")[:60] or cur["eta"], json.dumps(events, ensure_ascii=False),
             cur["code"] or code, cur["courier"] or str(s.get("courier") or "")[:60],
             cur["supplier"] or str(s.get("supplier") or "")[:80], stamp, cur["id"]))
        return cur["id"], new_step == 4 and cur["step"] < 4

    def shipments(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM shipments WHERE received=0 OR updated > ? "
                             "ORDER BY received, step = 4, updated DESC",
                             ((self.now() - timedelta(days=30)).isoformat(),))
        for r in rows:
            events = json.loads(r.pop("events") or "[]")
            by_step = {}
            for e in events:
                by_step[e.get("step", 0)] = e
            r["steps"] = [{"title": title, "when": by_step.get(i, {}).get("when", ""),
                           "text": by_step.get(i, {}).get("text", "")} for i, title in enumerate(STEPS)]
            r["status"] = STEPS[r["step"]] if not r["received"] else "Recibido"
            r["received"] = bool(r["received"])
            r["notify"] = bool(r["notify"])
        return rows

    def shipment_set(self, sid: int, notify: bool | None = None, received: bool | None = None) -> bool:
        rows = self.db.query("SELECT item, notify, received FROM shipments WHERE id=?", (sid,))
        if not rows:
            return False
        if notify is not None:
            self.db.execute("UPDATE shipments SET notify=? WHERE id=?", (int(notify), sid))
        if received is not None:
            self.db.execute("UPDATE shipments SET received=?, step=CASE WHEN ? THEN 4 ELSE step END, "
                            "updated=? WHERE id=?", (int(received), int(received), self.now().isoformat(), sid))
            if received:
                self.note(f"📦 Envío de {rows[0]['item']} marcado como recibido desde el panel.")
        return True

    # -------------------------------------------------------- projects
    def project(self, pid: int) -> dict | None:
        rows = self.db.query("SELECT id, title, date, notes FROM projects WHERE id=?", (pid,))
        if not rows:
            return None
        p = rows[0]
        p["items"] = proj.project_items(self.db, pid)
        p["done"], p["total"] = proj.progress(self.db, pid)
        return p

    def toggle_item(self, item_id: int) -> bool:
        rows = self.db.query("SELECT done FROM project_items WHERE id=?", (item_id,))
        if not rows:
            return False
        self.db.execute("UPDATE project_items SET done=? WHERE id=?", (0 if rows[0]["done"] else 1, item_id))
        return True

    def create_project(self, title: str) -> int:
        pid = self.db.execute("INSERT INTO projects(title) VALUES(?)", (title.strip()[:80],))
        self.note(f"📋 Lista nueva creada desde el panel: '{title.strip()[:80]}' (proyecto #{pid}).")
        return pid

    def rename_project(self, pid: int, title: str) -> bool:
        if not title.strip() or not self.db.query("SELECT 1 FROM projects WHERE id=?", (pid,)):
            return False
        self.db.execute("UPDATE projects SET title=? WHERE id=?", (title.strip()[:80], pid))
        return True

    def delete_project(self, pid: int) -> bool:
        rows = self.db.query("SELECT title FROM projects WHERE id=?", (pid,))
        if not rows:
            return False
        self.db.execute("DELETE FROM project_items WHERE project_id=?", (pid,))
        self.db.execute("DELETE FROM projects WHERE id=?", (pid,))
        self.note(f"🗑 Lista '{rows[0]['title']}' eliminada desde el panel.")
        return True

    def update_item(self, item_id: int, text: str | None = None, who: str | None = None) -> bool:
        rows = self.db.query("SELECT text, who FROM project_items WHERE id=?", (item_id,))
        if not rows or (text is not None and not text.strip()):
            return False
        self.db.execute("UPDATE project_items SET text=?, who=? WHERE id=?",
                        ((text.strip()[:200] if text is not None else rows[0]["text"]),
                         (who.strip()[:60] if who is not None else rows[0]["who"]), item_id))
        return True

    def delete_item(self, item_id: int) -> bool:
        if not self.db.query("SELECT 1 FROM project_items WHERE id=?", (item_id,)):
            return False
        self.db.execute("DELETE FROM project_items WHERE id=?", (item_id,))
        return True

    def add_item(self, pid: int, lst: str, text: str, who: str = "") -> bool:
        if not self.db.query("SELECT 1 FROM projects WHERE id=?", (pid,)):
            return False
        return proj.add_items(self.db, pid, [{"list": lst, "text": text, "who": who}]) == 1
