"""Life admin: expenses and recurring bills."""
import unicodedata

from .base import Skill, Tool, schema, today

TABLES = """
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, amount REAL, currency TEXT,
    category TEXT, description TEXT
);
CREATE TABLE IF NOT EXISTS expense_categories (
    name TEXT PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, amount REAL, currency TEXT,
    day_of_month INTEGER, notes TEXT
);
"""

# Categories start in Spanish; the user can add their own (panel or chat).
DEFAULT_CATEGORIES = ["supermercado", "comida", "transporte", "servicios", "salud", "hogar",
                      "compras", "ocio", "educación", "regalos", "otros"]
# Old English names (from before) -> Spanish.
ENGLISH = {"food": "comida", "groceries": "supermercado", "grocery": "supermercado",
           "restaurant": "comida", "restaurants": "comida", "eating out": "comida", "dining": "comida",
           "transport": "transporte", "transportation": "transporte", "fuel": "transporte",
           "gas": "transporte", "taxi": "transporte", "shopping": "compras", "clothes": "compras",
           "bills": "servicios", "bill": "servicios", "utilities": "servicios",
           "subscriptions": "servicios", "fun": "ocio", "entertainment": "ocio", "leisure": "ocio",
           "health": "salud", "pharmacy": "salud", "home": "hogar", "house": "hogar",
           "education": "educación", "gifts": "regalos", "gift": "regalos", "other": "otros",
           "others": "otros", "misc": "otros", "miscellaneous": "otros"}


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text.strip().lower())
                   if unicodedata.category(c) != "Mn")


def category_names(db) -> list[str]:
    """The user's categories, the most used first."""
    return [r["name"] for r in db.query(
        "SELECT c.name, (SELECT COUNT(*) FROM expenses e WHERE e.category = c.name) AS n "
        "FROM expense_categories c ORDER BY c.name = 'otros', n DESC, c.name")]


def clean_category(db, name: str | None) -> str:
    """Match a name to an existing category (any case or accents, old English names)."""
    raw = " ".join((name or "").split())[:40].lower()
    if not raw:
        return "otros"
    raw = ENGLISH.get(raw, raw)
    by_plain = {_plain(c): c for c in category_names(db)}
    return by_plain.get(_plain(raw), raw)


def add_category(db, name: str) -> str | None:
    name = " ".join((name or "").split())[:40].lower()
    if not name:
        return None
    existing = clean_category(db, name)
    if existing in category_names(db):
        return existing
    db.execute("INSERT OR IGNORE INTO expense_categories(name) VALUES(?)", (name,))
    return name


def translate_categories(db) -> None:
    """One-off: rename old English categories to Spanish and list every used category."""
    for table in ("expenses", "budgets"):
        if not db.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)):
            continue
        for en, es in ENGLISH.items():
            if table == "budgets" and db.query("SELECT 1 FROM budgets WHERE category=?", (es,)):
                db.execute("DELETE FROM budgets WHERE lower(category)=?", (en,))
            db.execute(f"UPDATE {table} SET category=? WHERE lower(trim(category))=?", (es, en))
    for r in db.query("SELECT DISTINCT lower(trim(category)) AS c FROM expenses "
                      "WHERE category IS NOT NULL AND trim(category) != ''"):
        db.execute("UPDATE expenses SET category=? WHERE lower(trim(category))=? AND category != ?",
                   (r["c"], r["c"], r["c"]))
        db.execute("INSERT OR IGNORE INTO expense_categories(name) VALUES(?)", (r["c"],))


def expense_add(a, ctx):
    cat = clean_category(ctx.db, a.get("category"))
    if cat not in category_names(ctx.db):
        add_category(ctx.db, cat)
    eid = ctx.db.execute(
        "INSERT INTO expenses(day, amount, currency, category, description) VALUES(?,?,?,?,?)",
        (a.get("date") or today(ctx).isoformat(), float(a["amount"]),
         a.get("currency") or ctx.config.currency, cat, a.get("description", "")))
    return f"Expense #{eid} logged in '{cat}'."


def expense_categories(a, ctx):
    return category_names(ctx.db)


def expense_category_add(a, ctx):
    name = add_category(ctx.db, a.get("name", ""))
    return f"Category '{name}' is ready." if name else "The category needs a name."


def expense_summary(a, ctx):
    month = a.get("month") or today(ctx).strftime("%Y-%m")
    totals = ctx.db.query(
        "SELECT category, currency, ROUND(SUM(amount), 2) AS total, COUNT(*) AS n FROM expenses "
        "WHERE day LIKE ? GROUP BY category, currency ORDER BY total DESC", (month + "%",))
    items = ctx.db.query(
        "SELECT id, day, amount, currency, category, description FROM expenses "
        "WHERE day LIKE ? ORDER BY day DESC LIMIT 50", (month + "%",))
    return {"month": month, "totals_by_category": totals, "items": items}


def expense_delete(a, ctx):
    ctx.db.execute("DELETE FROM expenses WHERE id=?", (a["expense_id"],))
    return f"Expense #{a['expense_id']} deleted."


def bill_add(a, ctx):
    bid = ctx.db.execute(
        "INSERT INTO bills(name, amount, currency, day_of_month, notes) VALUES(?,?,?,?,?)",
        (a["name"], a.get("amount"), a.get("currency") or ctx.config.currency, int(a["day_of_month"]),
         a.get("notes", "")))
    return f"Bill #{bid} saved. It will appear in the daily briefing a few days before it's due."


def bill_list(a, ctx):
    return ctx.db.query("SELECT * FROM bills ORDER BY day_of_month") or "No bills saved."


def bill_delete(a, ctx):
    ctx.db.execute("DELETE FROM bills WHERE id=?", (a["bill_id"],))
    return f"Bill #{a['bill_id']} removed."


class AdminSkill(Skill):
    def __init__(self):
        super().__init__(
            name="Life admin (expenses & bills)",
            description="Track spending and recurring bills.",
            instructions=(
                "Log expenses when the user mentions spending money, in the default currency "
                "unless they say otherwise. Expense categories are in Spanish and belong to the "
                "user: use one of theirs (listed at the end of these instructions; if none fits, "
                "'otros'). Create a new category only when the user asks for it "
                "(expense_category_add). Recurring bills (rent, phone, subscriptions) go in "
                "bills; mention upcoming ones in the morning briefing."
            ),
            tools=[
                Tool("expense_add", "Log an expense.",
                     schema({"amount": {"type": "number"}, "currency": {"type": "string"},
                             "category": {"type": "string",
                                          "description": "One of the user's categories, in Spanish (e.g. supermercado, comida, transporte, servicios, otros)"},
                             "description": {"type": "string"},
                             "date": {"type": "string", "description": "YYYY-MM-DD, default today"}},
                            ["amount"]), expense_add),
                Tool("expense_categories", "List the user's expense categories.", schema({}),
                     expense_categories),
                Tool("expense_category_add", "Create a new expense category (only when the user asks).",
                     schema({"name": {"type": "string", "description": "In Spanish, e.g. 'nafta'"}},
                            ["name"]), expense_category_add),
                Tool("expense_summary", "Spending summary for a month (YYYY-MM).",
                     schema({"month": {"type": "string"}}), expense_summary),
                Tool("expense_delete", "Delete an expense entry.",
                     schema({"expense_id": {"type": "integer"}}, ["expense_id"]), expense_delete),
                Tool("bill_add", "Save a recurring monthly bill.",
                     schema({"name": {"type": "string"}, "amount": {"type": "number"},
                             "currency": {"type": "string"}, "day_of_month": {"type": "integer"},
                             "notes": {"type": "string"}}, ["name", "day_of_month"]), bill_add),
                Tool("bill_list", "List recurring bills.", schema({}), bill_list),
                Tool("bill_delete", "Remove a recurring bill.",
                     schema({"bill_id": {"type": "integer"}}, ["bill_id"]), bill_delete),
            ],
        )

    def setup(self, db, config):
        db.executescript(TABLES)
        if not db.get("expense_categories_ready"):
            for name in DEFAULT_CATEGORIES:
                db.execute("INSERT OR IGNORE INTO expense_categories(name) VALUES(?)", (name,))
            translate_categories(db)
            db.set("expense_categories_ready", True)
