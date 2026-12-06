"""Projects: titled to-do lists the owner creates, ticks off, edits and deletes in the panel.
A project can optionally group its items (e.g. guests and shopping for a party)."""
from .base import Skill, Tool, schema

TABLES = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, date TEXT, notes TEXT DEFAULT '',
    closed INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS project_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, list TEXT, text TEXT,
    who TEXT DEFAULT '', done INTEGER DEFAULT 0
);
"""
DEFAULT_LIST = "tareas"  # a plain to-do list; other names only when the user wants groups
ITEM = {"type": "object", "properties": {
    "text": {"type": "string"},
    "list": {"type": "string", "description": "Optional group name. Leave empty for a plain to-do list; "
                                              "use groups only if the user asks (e.g. invitados, compras)."},
    "who": {"type": "string", "description": "Optional: who takes care of it"}},
    "required": ["text"]}


def find_project(db, ref) -> dict | None:
    """By id, or by (part of) the title among open projects."""
    if str(ref).isdigit():
        rows = db.query("SELECT * FROM projects WHERE id=?", (int(ref),))
    else:
        rows = db.query("SELECT * FROM projects WHERE title LIKE ? ORDER BY closed, id DESC",
                        (f"%{ref}%",))
    return rows[0] if rows else None


def project_items(db, pid: int) -> list[dict]:
    return db.query("SELECT id, list, text, who, done FROM project_items WHERE project_id=? "
                    "ORDER BY id", (pid,))


def add_items(db, pid: int, items: list[dict]) -> int:
    n = 0
    for it in items or []:
        text = (it.get("text") or "").strip()
        if text:
            db.execute("INSERT INTO project_items(project_id, list, text, who) VALUES(?,?,?,?)",
                       (pid, (it.get("list") or DEFAULT_LIST).strip().lower(), text,
                        (it.get("who") or "").strip()))
            n += 1
    return n


def progress(db, pid: int) -> tuple[int, int]:
    row = db.query("SELECT COUNT(*) AS total, COALESCE(SUM(done), 0) AS done "
                   "FROM project_items WHERE project_id=?", (pid,))[0]
    return int(row["done"]), int(row["total"])


def project_create(a, ctx):
    pid = ctx.db.execute("INSERT INTO projects(title, date, notes) VALUES(?,?,?)",
                         (a["title"], a.get("date"), a.get("notes", "")))
    n = add_items(ctx.db, pid, a.get("items", []))
    return f"Project #{pid} '{a['title']}' created with {n} items. It shows in the home panel."


def project_add_items(a, ctx):
    p = find_project(ctx.db, a["project"])
    if not p:
        return f"No project matches '{a['project']}'."
    n = add_items(ctx.db, p["id"], a["items"])
    return f"Added {n} items to '{p['title']}'."


def project_update_item(a, ctx):
    rows = ctx.db.query("SELECT * FROM project_items WHERE id=?", (a["item_id"],))
    if not rows:
        return "No such item."
    it = rows[0]
    ctx.db.execute("UPDATE project_items SET text=?, who=?, done=? WHERE id=?",
                   (a.get("text", it["text"]), a.get("who", it["who"]),
                    int(a.get("done", it["done"])), it["id"]))
    return "Updated."


def project_remove_item(a, ctx):
    ctx.db.execute("DELETE FROM project_items WHERE id=?", (a["item_id"],))
    return "Removed."


def project_list(a, ctx):
    rows = ctx.db.query("SELECT id, title, date FROM projects WHERE closed=0 ORDER BY id DESC")
    for r in rows:
        r["done"], r["total"] = progress(ctx.db, r["id"])
    return rows or "No open projects."


def project_show(a, ctx):
    p = find_project(ctx.db, a["project"])
    if not p:
        return f"No project matches '{a['project']}'."
    return {**p, "items": project_items(ctx.db, p["id"])}


def project_close(a, ctx):
    p = find_project(ctx.db, a["project"])
    if not p:
        return f"No project matches '{a['project']}'."
    ctx.db.execute("UPDATE projects SET closed=1 WHERE id=?", (p["id"],))
    return f"'{p['title']}' closed."


class ProjectsSkill(Skill):
    def __init__(self):
        super().__init__(
            name="Projects",
            description="Projects: titled to-do lists with progress",
            instructions=(
                "A project is a to-do list with a title the user chooses (e.g. 'Mudanza', "
                "'Video del gimnasio'). Create it with exactly the tasks the user gives; if they "
                "ask you to plan it, propose a short list of concrete tasks. Leave 'list' empty: "
                "use groups only when the user asks for them. The user also creates, edits, ticks "
                "and deletes lists and tasks in the panel (Proyectos tab). Find items with "
                "project_show before changing them."
            ),
            tools=[
                Tool("project_create", "Create a project, optionally with its first items.",
                     schema({"title": {"type": "string"},
                             "date": {"type": "string", "description": "ISO date if known"},
                             "notes": {"type": "string"},
                             "items": {"type": "array", "items": ITEM}}, ["title"]), project_create),
                Tool("project_add_items", "Add items to a project's lists.",
                     schema({"project": {"type": "string", "description": "Project id or title"},
                             "items": {"type": "array", "items": ITEM}}, ["project", "items"]),
                     project_add_items),
                Tool("project_update_item", "Change an item: tick it off (done), rename it, "
                     "or set who takes care of it.",
                     schema({"item_id": {"type": "integer"}, "done": {"type": "boolean"},
                             "text": {"type": "string"}, "who": {"type": "string"}}, ["item_id"]),
                     project_update_item),
                Tool("project_remove_item", "Delete an item from a project.",
                     schema({"item_id": {"type": "integer"}}, ["item_id"]), project_remove_item),
                Tool("project_list", "Open projects with their progress.", schema({}), project_list),
                Tool("project_show", "A project with all its items (and their ids).",
                     schema({"project": {"type": "string"}}, ["project"]), project_show),
                Tool("project_close", "Close a finished project.",
                     schema({"project": {"type": "string"}}, ["project"]), project_close),
            ],
        )

    def setup(self, db, config):
        db.executescript(TABLES)
