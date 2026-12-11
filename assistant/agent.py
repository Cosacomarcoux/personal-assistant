"""The 'brain': talks to Claude, runs tools, and asks for approval when needed."""
import asyncio
import json
from urllib.parse import urlparse
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from anthropic import AsyncAnthropic

from .skills.base import Skill, Tool, ToolContext

log = logging.getLogger(__name__)

MAX_STEPS = 15  # safety limit on tool calls per message
# The latest turns that used tools replay their calls + results in the history: between
# TOOL_TURNS - TOOL_STEP + 1 and TOOL_TURNS of them. The cut moves in steps, not every turn,
# so the start of the conversation stays byte-identical and Claude reads it from the cache.
TOOL_TURNS = 6
TOOL_STEP = 3
RESULT_CHARS = 1200  # stored length of each tool result
STATUS_ES = {"done": "hecha", "rejected": "rechazada", "failed": "fallida"}


# Models that take no output_config.effort (sending it to them is an error).
NO_EFFORT = ("claude-3", "claude-haiku-4", "claude-sonnet-4-0", "claude-sonnet-4-2", "claude-sonnet-4-5",
             "claude-opus-4-0", "claude-opus-4-1", "claude-opus-4-2")


def effort_for(model: str, effort: str | None) -> dict:
    """Request settings for how much Claude thinks. Empty when unset or not supported."""
    effort = (effort or "").strip().lower()
    if effort in ("", "off", "default") or model.startswith(NO_EFFORT):
        return {}
    return {"output_config": {"effort": effort}}


def block_start(total: int, keep: int, step: int) -> int:
    """Where to cut a list of `total` items so at most `keep` remain, moving the cut in
    blocks of `step`. Between keep - step + 1 and keep items remain, and the first one
    only changes every `step` new items."""
    if total <= keep:
        return 0
    return -(-(total - keep) // step) * step


def mark_cached(message: dict) -> None:
    """Cache breakpoint at the end of the earlier conversation.

    The history is rebuilt the same way every time, so the next message finds this exact
    prefix in the cache and pays a tenth of the price for it. The automatic breakpoint at
    the very end can't do this alone: the newest message is shown differently once it
    becomes history (time stamp, shortened tool results).
    """
    content = message["content"]
    if isinstance(content, str):  # same tokens as a single text block
        message["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    elif content:
        content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}


def is_old_event(row: dict) -> bool:
    """Button notes saved by older versions as if the assistant had written them."""
    text = row.get("content") or ""
    return row["role"] == "assistant" and (text.startswith("(Tarea #") or text.startswith("(Desde el panel:"))


def collect_searches(blocks, found: dict) -> None:
    """Web searches in one API response: the query and the sources that came back."""
    for b in blocks:
        kind = getattr(b, "type", "")
        if kind == "server_tool_use" and getattr(b, "name", "") == "web_search":
            query = (getattr(b, "input", None) or {}).get("query", "")
            found.setdefault(b.id, {"query": query, "sources": []})["query"] = query
        elif kind == "web_search_tool_result":
            entry = found.setdefault(getattr(b, "tool_use_id", ""), {"query": "", "sources": []})
            content = getattr(b, "content", None)
            if isinstance(content, list):
                entry["sources"] = [{"title": (getattr(r, "title", "") or "")[:90],
                                     "url": getattr(r, "url", "") or ""} for r in content[:5]]
            else:
                entry["error"] = True


def searches_note(raw: str) -> str:
    try:
        items = json.loads(raw)
    except ValueError:
        return "búsquedas en internet hechas para la respuesta que sigue."
    parts = []
    for it in items:
        if it.get("error"):
            parts.append(f"«{it.get('query', '')}» (la búsqueda falló)")
            continue
        srcs = "; ".join(f"{s['title']} — {urlparse(s['url']).netloc}" for s in it.get("sources", []) if s.get("url"))
        parts.append(f"«{it.get('query', '')}»" + (f" → {srcs}" if srcs else ""))
    return "búsquedas en internet que hiciste para la respuesta que sigue: " + " | ".join(parts)


@dataclass
class AgentReply:
    text: str
    pending_ids: list[int] = field(default_factory=list)
    files: list = field(default_factory=list)  # (filename, bytes) to send with the reply


class Agent:
    def __init__(self, config, db, skills: list[Skill], client=None):
        self.config = config
        self.db = db
        self.skills = skills
        self.client = client or AsyncAnthropic(api_key=config.anthropic_api_key)
        self.tools: dict[str, Tool] = {t.name: t for s in skills for t in s.tools}
        self.server_tools = [st for s in skills for st in s.server_tools()]

    # ------------------------------------------------------------------
    def system_prompt(self, spoken: bool = False) -> list[dict]:
        """Stable instructions (cached together with the tools) + a short part that rarely changes.

        Everything here comes before the conversation, so it must stay byte-identical between
        requests: then the tools, the instructions and the earlier messages are all read from
        the cache. The current time changes every minute, so it goes in the user's latest
        message instead (see now_line).
        """
        skill_text = "\n\n".join(
            f"## {s.name}\n{s.instructions}".strip() for s in self.skills if s.instructions
        )
        stable = f"""You are {self.config.assistant_name}, the personal assistant of {self.config.owner_name}.
You chat with them on Telegram, so keep answers short, friendly and easy to read on a phone.
Telegram shows your replies as plain text, so never use markdown: no **bold**, no #
headings, no tables. For lists use simple lines starting with • or an emoji.
Your replies can also be read aloud as Telegram voice messages (by default voice messages
get a spoken reply; see the Voice section for how to change the sound).

Language: always reply in {self.config.language}, also in briefings, reminders and
reviews, even when these instructions or tool results are in English.
Default currency: {self.config.currency} (use it for money unless the user names another).

Always interpret times in the user's timezone ({self.config.timezone}) unless told otherwise.
The current date and time is at the start of the user's latest message, as [Now: …].

Rules:
- Use your tools to get real information. Never invent emails, events or facts.
- Only say you checked, found or confirmed something if a tool result in this conversation
  shows it. If you didn't check, say so, or check now. If you're unsure, check again
  rather than guess.
- Never say an action is queued, sent, booked or deleted unless a tool result in THIS reply
  says so. Never end a reply promising to do something "now": either call the tools in the
  same reply or say plainly what you have not done yet.
- Many similar actions (e.g. deleting 20 events): request them all at once, several tool
  calls in one reply. The user then gets an "Approve all" button.
- You cannot approve actions yourself. If the user approves in text ("ok, do it all"), tell
  them to press the ✅ buttons or "Approve all" under the requests.
- Lines in [Registro de la app: …] are facts the app recorded when the user tapped a button
  (a task ticked off, mail archived, a reminder accepted). They are true, you did not write
  them, and you must not "correct" them. To know the current state, check with your tools.
- A [Registro de la app: búsquedas en internet …] line right before one of your earlier
  replies lists the web searches you really did for it and the sources you got. That reply
  was checked: do not take it back or call it invented. Only replies with no such line and
  no tool results behind them were not checked.
- Earlier user messages start with [when they were sent], added by the system; use it to
  tell what "today" or "tomorrow" meant back then. Older turns keep only the text.
- Some actions (sending email, creating/deleting events, etc.) need the user's approval.
  When you call such a tool it is NOT executed yet: the user gets Approve/Reject buttons.
  Tell them briefly what you prepared and that it is waiting for their approval.
- If a request is ambiguous and the wrong guess would matter, ask one short question.
- If a tool fails because an account isn't connected, tell the user how to connect it.

{skill_text}

{self.config.extra_instructions}""".strip()
        volatile = ""
        if "expense_add" in self.tools:
            try:
                from .skills.admin import category_names
                cats = category_names(self.db)
            except Exception:
                cats = []
            if cats:
                volatile += "The user's expense categories: " + ", ".join(cats) + "."
        if spoken:
            volatile += ("\nThe user sent a voice message and your reply will be read aloud. "
                         "Answer in 1-3 short, natural sentences. No lists, links or emojis. "
                         "Offer more detail only if they ask.")
        blocks = [
            # 1 hour: chats come in bursts spread over the day, so the ~10k-token tools +
            # instructions survive the pauses (5-minute entries would be rewritten each time).
            {"type": "text", "text": stable, "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        ]
        if volatile.strip():
            blocks.append({"type": "text", "text": volatile.strip()})
        return blocks

    def now_line(self) -> str:
        now = datetime.now(ZoneInfo(self.config.timezone))
        return f"[Now: {now:%A %d %B %Y, %H:%M} ({self.config.timezone})]"

    def _all_tools(self) -> list[dict]:
        return [t.to_api() for t in self.tools.values()] + self.server_tools

    def _stamp(self, created_at: str | None) -> str:
        if not created_at:
            return ""
        dt = datetime.fromisoformat(created_at).replace(tzinfo=timezone.utc)
        return f"[{dt.astimezone(ZoneInfo(self.config.timezone)):%a %d %b %H:%M}] "

    def _history_messages(self, chat_id: int) -> list[dict]:
        """Past turns, so roles alternate (required by the API).

        User messages carry when they were sent. The last few turns also replay the
        tools that were called and (shortened) what they returned, as real tool
        blocks: the assistant can then see what it actually checked, instead of
        only its own earlier claims.
        """
        limit = max(4, self.config.history_turns * 4)
        rows = self.db.history_block(chat_id, limit, limit // 2)
        while rows and rows[0]["role"] != "user":  # never start mid-turn
            rows.pop(0)
        tool_rows = [i for i, r in enumerate(rows) if r["role"] == "tools"]
        detailed = set(tool_rows[block_start(len(tool_rows), TOOL_TURNS, TOOL_STEP):])
        msgs: list[dict] = []

        def add_text(role: str, text: str) -> None:
            if msgs and msgs[-1]["role"] == role and isinstance(msgs[-1]["content"], str):
                msgs[-1]["content"] += "\n\n" + text
            elif msgs and msgs[-1]["role"] == role:  # after tool results: keep roles alternating
                msgs[-1]["content"].append({"type": "text", "text": text})
            else:
                msgs.append({"role": role, "content": text})

        for i, row in enumerate(rows):
            if row["role"] == "user":
                add_text("user", self._stamp(row.get("created_at")) + row["content"])
            elif row["role"] == "event" or is_old_event(row):
                add_text("user", f"[Registro de la app: {row['content'].strip('()')}]")
            elif row["role"] == "assistant":
                add_text("assistant", row["content"])
            elif row["role"] == "searches":
                add_text("user", "[Registro de la app: " + searches_note(row["content"]) + "]")
            elif i in detailed:
                for step in json.loads(row["content"]):
                    msgs.append({"role": "assistant", "content": [
                        {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]}
                        for c in step]})
                    msgs.append({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": c["id"], "content": c["result"]}
                        for c in step]})
        return msgs

    # ------------------------------------------------------------------
    async def run_tool(self, tool: Tool, args: dict, chat_id: int, files: list | None = None) -> str:
        ctx = ToolContext(db=self.db, config=self.config, chat_id=chat_id,
                          files=files if files is not None else [])
        try:
            result = await asyncio.to_thread(tool.handler, args, ctx)
        except Exception as e:  # the model sees the error and can recover
            log.exception("Tool %s failed", tool.name)
            return f"ERROR: {type(e).__name__}: {e}"
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)

    async def handle(self, chat_id: int, user_text: str, remember: bool = True,
                     spoken: bool = False, attachments: list[dict] | None = None,
                     use_history: bool | None = None, record_as: str | None = None,
                     model: str | None = None, effort: str | None = None) -> AgentReply:
        """attachments: Claude content blocks (photos, PDFs) sent along with this message.
        remember: save this turn; use_history: send earlier turns (default: same as remember);
        record_as: what to save as the user's message (e.g. a short label for a long prompt);
        model / effort: override the chat settings (e.g. a cheaper model for scheduled jobs)."""
        use_history = remember if use_history is None else use_history
        messages = self._history_messages(chat_id) if use_history else []
        prompt = self.now_line() + "\n" + user_text
        if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], str):
            prompt = messages.pop()["content"] + "\n\n" + prompt  # merge, roles must alternate
        if messages:  # the earlier conversation is cached up to here (see mark_cached)
            mark_cached(messages[-1])
        content = [*attachments, {"type": "text", "text": prompt}] if attachments else prompt
        messages.append({"role": "user", "content": content})

        pending: list[int] = []
        files: list = []
        steps: list[list[dict]] = []  # tool calls per step, saved with the turn
        searches: dict[str, dict] = {}  # web searches (run by Anthropic, not by our tools)
        final_text = ""
        system = self.system_prompt(spoken)  # build once: must stay identical within a turn
        # Voice: think less and answer shorter, so the spoken reply arrives fast.
        if spoken:
            model = model or self.config.voice_model or self.config.model
            speed = effort_for(model, self.config.voice_effort)
        else:
            model = model or self.config.model
            speed = effort_for(model, effort or self.config.effort)
        for _ in range(MAX_STEPS):
            resp = await self.client.messages.create(
                model=model,
                **speed,
                max_tokens=4096,
                # Caches the growing conversation, so each step of the tool loop
                # re-reads the earlier steps at ~10% of the normal input price.
                cache_control={"type": "ephemeral"},
                system=system,
                tools=self._all_tools(),
                messages=messages,
            )
            if usage := getattr(resp, "usage", None):  # check cache hits in the Railway logs
                log.info("tokens: input=%s cache_read=%s cache_write=%s output=%s",
                         usage.input_tokens, usage.cache_read_input_tokens,
                         usage.cache_creation_input_tokens, usage.output_tokens)
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if text:
                final_text = text
            collect_searches(resp.content, searches)

            if resp.stop_reason == "pause_turn":  # long web search: just continue
                messages.append({"role": "assistant", "content": resp.content})
                continue
            if resp.stop_reason != "tool_use":
                break

            messages.append({"role": "assistant", "content": resp.content})
            results, calls = [], []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                tool = self.tools.get(block.name)
                if tool is None:
                    out = f"ERROR: unknown tool {block.name}"
                elif tool.needs_approval:
                    pid = self.db.execute(
                        "INSERT INTO pending_actions(chat_id, tool, args, summary) VALUES(?,?,?,?)",
                        (chat_id, tool.name, json.dumps(block.input), tool.summary(block.input)),
                    )
                    pending.append(pid)
                    out = (f"Not executed yet: queued as action #{pid}. The user now sees "
                           "Approve/Reject buttons. Do not say it is done.")
                else:
                    out = await self.run_tool(tool, block.input, chat_id, files)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
                short = out if len(out) <= RESULT_CHARS else out[:RESULT_CHARS] + " …[shortened]"
                calls.append({"id": block.id, "name": block.name, "input": block.input, "result": short})
            messages.append({"role": "user", "content": results})
            steps.append(calls)
        else:
            final_text = final_text or "Perdón, eso llevó demasiados pasos. ¿Lo podés dividir en partes?"

        final_text = final_text or "Listo."
        if remember:
            note = f" [attached {len(attachments)} file(s)]" if attachments else ""
            self.db.add_message(chat_id, "user", (record_as or user_text) + note)
            if steps:  # what was actually checked, so later turns can rely on it
                self.db.add_message(chat_id, "tools", json.dumps(steps, ensure_ascii=False, default=str))
            if searches:  # so a later turn knows this reply was really looked up
                self.db.add_message(chat_id, "searches",
                                    json.dumps(list(searches.values()), ensure_ascii=False))
            self.db.add_message(chat_id, "assistant", final_text)
        return AgentReply(final_text, pending, files)

    # ------------------------------------------------------------------
    async def resolve_action(self, action_id: int, approve: bool) -> str:
        rows = self.db.query("SELECT * FROM pending_actions WHERE id=?", (action_id,))
        if not rows:
            return "Esa acción ya no existe."
        row = rows[0]
        if row["status"] != "pending":
            return f"Ya estaba {STATUS_ES.get(row['status'], row['status'])}."
        if not approve:
            self.db.execute("UPDATE pending_actions SET status='rejected' WHERE id=?", (action_id,))
            self.db.add_message(row["chat_id"], "assistant",
                                f"(Action #{action_id} '{row['tool']}' was rejected by the user.)")
            return "Rechazada. No se hizo nada."
        tool = self.tools.get(row["tool"])
        if tool is None:
            return "Esa herramienta ya no está disponible."
        result = await self.run_tool(tool, json.loads(row["args"]), row["chat_id"])
        status = "failed" if result.startswith("ERROR") else "done"
        self.db.execute("UPDATE pending_actions SET status=? WHERE id=?", (status, action_id))
        self.db.add_message(row["chat_id"], "assistant",
                            f"(Action #{action_id} '{row['tool']}' approved; result: {result[:500]})")
        return ("Hecho ✅" if status == "done" else "Falló ❌") + f"\n{result[:1000]}"
