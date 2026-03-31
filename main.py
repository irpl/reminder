import os
import sqlite3
import logging
from datetime import datetime
from calendar import monthrange
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

# --- Config ---
DB_PATH = os.getenv("DB_PATH", "/data/reminders.db")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "111981945")
TZ = os.getenv("TZ", "America/Jamaica")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fab-reminders")


# --- Database ---
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS reminders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            title       TEXT    NOT NULL,
            message     TEXT    NOT NULL DEFAULT '',
            schedule_type TEXT  NOT NULL DEFAULT 'days_before_month_end',
            schedule_value INTEGER NOT NULL DEFAULT 3,
            send_hour   INTEGER NOT NULL DEFAULT 5,
            active      INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS sent_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            reminder_id INTEGER NOT NULL,
            sent_date   TEXT    NOT NULL,
            sent_at     TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            UNIQUE(reminder_id, sent_date)
        );
    """)
    conn.close()


# --- Scheduler logic ---
async def check_and_send():
    now = datetime.now()
    today = now.date()
    current_hour = now.hour

    conn = get_db()
    reminders = conn.execute("SELECT * FROM reminders WHERE active = 1").fetchall()

    for r in reminders:
        if current_hour != r["send_hour"]:
            continue

        should_send = False

        if r["schedule_type"] == "days_before_month_end":
            _, last_day = monthrange(today.year, today.month)
            days_remaining = last_day - today.day
            if days_remaining < r["schedule_value"]:
                should_send = True

        elif r["schedule_type"] == "day_of_month":
            if today.day == r["schedule_value"]:
                should_send = True

        if not should_send:
            continue

        already = conn.execute(
            "SELECT 1 FROM sent_log WHERE reminder_id = ? AND sent_date = ?",
            (r["id"], today.isoformat()),
        ).fetchone()
        if already:
            continue

        try:
            body = f"{r['title']}\n{r['message']}" if r["message"] else r["title"]
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                    json={"chat_id": TELEGRAM_CHAT_ID, "text": body},
                )
                resp.raise_for_status()

            conn.execute(
                "INSERT INTO sent_log (reminder_id, sent_date) VALUES (?, ?)",
                (r["id"], today.isoformat()),
            )
            conn.commit()
            logger.info(f"Sent: {r['title']}")
        except Exception as e:
            logger.error(f"Failed to send '{r['title']}': {e}")

    conn.close()


# --- App lifecycle ---
scheduler = AsyncIOScheduler(timezone=TZ)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    scheduler.add_job(check_and_send, CronTrigger(minute="0,30"), id="checker")
    scheduler.start()
    logger.info("Scheduler started")
    yield
    scheduler.shutdown()


app = FastAPI(title="Fab Reminders", lifespan=lifespan)


# --- Pydantic models ---
class ReminderIn(BaseModel):
    title: str
    message: str = ""
    schedule_type: str = "days_before_month_end"
    schedule_value: int = 3
    send_hour: int = 5
    active: bool = True


# --- API routes ---
@app.get("/api/reminders")
def list_reminders():
    conn = get_db()
    rows = conn.execute("SELECT * FROM reminders ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/reminders")
def create_reminder(data: ReminderIn):
    conn = get_db()
    cur = conn.execute(
        """INSERT INTO reminders (title, message, schedule_type, schedule_value, send_hour, active)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (data.title, data.message, data.schedule_type, data.schedule_value, data.send_hour, int(data.active)),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM reminders WHERE id = ?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@app.put("/api/reminders/{reminder_id}")
def update_reminder(reminder_id: int, data: ReminderIn):
    conn = get_db()
    conn.execute(
        """UPDATE reminders
           SET title=?, message=?, schedule_type=?, schedule_value=?, send_hour=?, active=?
           WHERE id=?""",
        (data.title, data.message, data.schedule_type, data.schedule_value, data.send_hour, int(data.active), reminder_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Not found")
    return dict(row)


@app.delete("/api/reminders/{reminder_id}")
def delete_reminder(reminder_id: int):
    conn = get_db()
    conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
    conn.execute("DELETE FROM sent_log WHERE reminder_id = ?", (reminder_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/reminders/{reminder_id}/toggle")
def toggle_reminder(reminder_id: int):
    conn = get_db()
    conn.execute("UPDATE reminders SET active = 1 - active WHERE id = ?", (reminder_id,))
    conn.commit()
    row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Not found")
    return dict(row)


@app.post("/api/reminders/{reminder_id}/test")
async def test_reminder(reminder_id: int):
    conn = get_db()
    r = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(404, "Not found")

    body = f"[TEST] {r['title']}\n{r['message']}" if r["message"] else f"[TEST] {r['title']}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": body},
            )
            resp.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"Telegram send failed: {e}")
    return {"ok": True}


@app.get("/api/log")
def get_sent_log():
    conn = get_db()
    rows = conn.execute("""
        SELECT sl.*, r.title AS reminder_title
        FROM sent_log sl
        JOIN reminders r ON sl.reminder_id = r.id
        ORDER BY sl.sent_at DESC
        LIMIT 50
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# --- Serve UI ---
@app.get("/", response_class=HTMLResponse)
def index():
    with open("/app/static/index.html") as f:
        return f.read()
