"""
EduPulse — Real-Time Classroom Intelligence Backend
====================================================
Run with:
    uvicorn server:app --host 0.0.0.0 --port 8000 --reload

Serves:
  - REST API  → /api/*
  - WebSocket → /ws/{role}/{session_id}/{client_id}
  - Static    → / (index.html, teacher.html, student.html, worker.js)
"""

from __future__ import annotations
import asyncio, json, logging, math, os, random, string, time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import (
    Column, Integer, Float, String, Boolean, Text, DateTime,
    ForeignKey, create_engine, event
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship, Session

# ──────────────────────────────────────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────────────────────────────────────

AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "")   # e.g. https://YOUR-RESOURCE.openai.azure.com
AZURE_OPENAI_KEY      = os.getenv("AZURE_OPENAI_KEY", "")
AZURE_OPENAI_DEPLOY   = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
AZURE_API_VERSION     = "2024-02-01"

DB_PATH = Path(__file__).parent / "edupulse.db"
STATIC  = Path(__file__).parent / "static"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("edupulse")

# ──────────────────────────────────────────────────────────────────────────────
# DATABASE
# ──────────────────────────────────────────────────────────────────────────────

Base = declarative_base()
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})

@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_con, _):
    dbapi_con.execute("PRAGMA journal_mode=WAL")
    dbapi_con.execute("PRAGMA foreign_keys=ON")

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


class DBSession(Base):
    __tablename__ = "sessions"
    id          = Column(String(8),  primary_key=True)
    name        = Column(String(120), nullable=False)
    task_desc   = Column(Text, default="")
    created_at  = Column(DateTime, default=datetime.utcnow)
    ended_at    = Column(DateTime, nullable=True)
    active      = Column(Boolean, default=True)
    students    = relationship("DBStudent", back_populates="session", cascade="all,delete")
    events      = relationship("DBEvent",   back_populates="session", cascade="all,delete")


class DBStudent(Base):
    __tablename__ = "students"
    id              = Column(String(64), primary_key=True)   # client-generated UUID
    session_id      = Column(String(8),  ForeignKey("sessions.id"), nullable=False)
    name            = Column(String(80), nullable=False)
    color           = Column(String(16), default="#1a7a6e")
    joined_at       = Column(DateTime,   default=datetime.utcnow)
    last_seen       = Column(DateTime,   default=datetime.utcnow)
    # live metrics (updated on each telemetry tick)
    progress        = Column(Float,   default=0.0)
    understanding   = Column(Float,   default=0.0)
    idle_seconds    = Column(Integer, default=0)
    hint_count      = Column(Integer, default=0)
    hint_level      = Column(Integer, default=0)
    paste_count     = Column(Integer, default=0)
    error_count     = Column(Integer, default=0)
    tasks_completed = Column(Integer, default=0)
    flagged         = Column(Boolean, default=False)
    active          = Column(Boolean, default=True)
    session         = relationship("DBSession", back_populates="students")


class DBEvent(Base):
    __tablename__ = "events"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    session_id  = Column(String(8), ForeignKey("sessions.id"), nullable=False)
    student_id  = Column(String(64), nullable=True)
    kind        = Column(String(32), nullable=False)   # TELEMETRY | PASTE | HINT | TASK_COMPLETE | CONFUSION
    payload     = Column(Text, default="{}")
    ts          = Column(DateTime, default=datetime.utcnow)
    session     = relationship("DBSession", back_populates="events")


Base.metadata.create_all(engine)

# ──────────────────────────────────────────────────────────────────────────────
# IN-MEMORY WEBSOCKET REGISTRY
# ──────────────────────────────────────────────────────────────────────────────

# { session_id: { client_id: WebSocket } }
teachers: dict[str, dict[str, WebSocket]] = defaultdict(dict)
students_ws: dict[str, dict[str, WebSocket]] = defaultdict(dict)

# confusion spike tracking: { session_id: { student_id: timestamp } }
stuck_at: dict[str, dict[str, float]] = defaultdict(dict)

# ──────────────────────────────────────────────────────────────────────────────
# UNDERSTANDING SCORE ENGINE
# ──────────────────────────────────────────────────────────────────────────────

def calc_understanding(
    progress: float,       # 0–100
    error_count: int,
    hint_count: int,
    idle_seconds: int,
    tasks_completed: int,
    total_tasks: int = 4,
) -> float:
    """
    Score = Completion*0.4 + Accuracy*0.3 - HintPenalty*0.2 - IdlePenalty*0.1
    Clamped 0–100.
    """
    completion  = progress / 100.0
    # accuracy degrades with errors, floors at 0
    accuracy    = max(0.0, 1.0 - (error_count * 0.08))
    hint_pen    = min(1.0, hint_count * 0.15)
    idle_pen    = min(1.0, idle_seconds / 300.0)   # 5 min → full penalty

    score = (completion * 0.4 + accuracy * 0.3 - hint_pen * 0.2 - idle_pen * 0.1) * 100
    return round(max(0.0, min(100.0, score)), 1)


def understanding_label(score: float) -> str:
    if score >= 65: return "on_track"
    if score >= 35: return "struggling"
    return "critical"

# ──────────────────────────────────────────────────────────────────────────────
# CONFUSION CLUSTER DETECTOR
# ──────────────────────────────────────────────────────────────────────────────

CONFUSION_THRESHOLD   = 3      # N students stuck simultaneously
CONFUSION_IDLE_SECS   = 90     # idle ≥ this → "stuck"
CONFUSION_WINDOW_SECS = 120    # all within this window

async def check_confusion_spike(session_id: str, db: Session):
    now = time.time()
    window = {
        sid: t for sid, t in stuck_at[session_id].items()
        if now - t < CONFUSION_WINDOW_SECS
    }
    stuck_at[session_id] = window

    if len(window) >= CONFUSION_THRESHOLD:
        names = []
        for sid in list(window.keys())[:CONFUSION_THRESHOLD]:
            s = db.query(DBStudent).filter_by(id=sid).first()
            if s: names.append(s.name)

        msg = {
            "type": "CONFUSION_SPIKE",
            "count": len(window),
            "names": names,
            "text": f"{len(window)} students have been idle for over {CONFUSION_IDLE_SECS}s simultaneously.",
        }
        await broadcast_teacher(session_id, msg)

# ──────────────────────────────────────────────────────────────────────────────
# BROADCAST HELPERS
# ──────────────────────────────────────────────────────────────────────────────

async def broadcast_teacher(session_id: str, payload: dict):
    dead = []
    for cid, ws in teachers[session_id].items():
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(cid)
    for cid in dead:
        teachers[session_id].pop(cid, None)


async def send_student(session_id: str, student_id: str, payload: dict):
    ws = students_ws[session_id].get(student_id)
    if ws:
        try:
            await ws.send_json(payload)
        except Exception:
            students_ws[session_id].pop(student_id, None)


async def broadcast_roster(session_id: str, db: Session):
    """Push full student roster snapshot to all teachers."""
    rows = db.query(DBStudent).filter_by(session_id=session_id, active=True).all()
    payload = {
        "type": "ROSTER",
        "students": [student_to_dict(s) for s in rows],
    }
    await broadcast_teacher(session_id, payload)


def student_to_dict(s: DBStudent) -> dict:
    return {
        "id":             s.id,
        "name":           s.name,
        "color":          s.color,
        "progress":       s.progress,
        "understanding":  s.understanding,
        "status":         understanding_label(s.understanding),
        "idleSeconds":    s.idle_seconds,
        "hintCount":      s.hint_count,
        "hintLevel":      s.hint_level,
        "pasteCount":     s.paste_count,
        "errorCount":     s.error_count,
        "tasksCompleted": s.tasks_completed,
        "flagged":        s.flagged,
    }

# ──────────────────────────────────────────────────────────────────────────────
# AI HINT ENGINE  (Azure OpenAI)
# ──────────────────────────────────────────────────────────────────────────────

HINT_SYSTEM = """You are EduPulse, an empathetic AI teaching assistant embedded in a live coding classroom.
Your job is to help students who are stuck — without giving away the answer.
Always respond in plain text, 2-4 sentences max.
Adapt your tone based on frustration level: higher frustration = warmer, more encouraging tone.
Level 1 → concept hint only (no code).
Level 2 → structural hint (describe the approach, mention relevant constructs).
Level 3 → partial pseudocode or skeleton only."""

async def generate_hint(
    task_desc: str,
    frustration_text: str,
    hint_level: int,
    student_name: str,
    error_count: int,
    idle_seconds: int,
) -> str:
    """Call Azure OpenAI to generate a progressive hint. Falls back to smart static hints."""

    level_label = ["Concept", "Structural", "Partial Solution"][min(hint_level, 2)]

    prompt = (
        f"Student: {student_name}\n"
        f"Task: {task_desc}\n"
        f"Idle time: {idle_seconds}s | Errors: {error_count} | Frustration note: \"{frustration_text or 'none'}\"\n"
        f"Required hint level: {hint_level+1} ({level_label})\n\n"
        f"Generate a {level_label} hint. Do NOT give the full solution."
    )

    if AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_KEY:
        url = (
            f"{AZURE_OPENAI_ENDPOINT.rstrip('/')}/openai/deployments/"
            f"{AZURE_OPENAI_DEPLOY}/chat/completions?api-version={AZURE_API_VERSION}"
        )
        headers = {"api-key": AZURE_OPENAI_KEY, "Content-Type": "application/json"}
        body = {
            "messages": [
                {"role": "system", "content": HINT_SYSTEM},
                {"role": "user",   "content": prompt},
            ],
            "max_tokens": 200,
            "temperature": 0.7,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"].strip()
        except Exception as e:
            log.warning(f"Azure OpenAI error: {e} — falling back to static hint")

    # ── Intelligent static fallback (no API needed for demo) ──────────────────
    fallbacks = [
        [
            f"Hey {student_name}, take a breath! Think about what the function is supposed to return — work backwards from the expected output.",
            f"Remember to break the problem into smaller pieces. What's the very first thing that needs to happen?",
            f"Consider what data type you're working with. What operations does that type support?",
        ],
        [
            f"Look carefully at your loop condition — when should it stop? Trace through it with a small example by hand.",
            f"Think about your function's base case first, then the recursive case. They should handle different situations.",
            f"Check your variable names — are you accidentally reusing a name that shadows something important?",
        ],
        [
            f"Here's a skeleton to guide you:\n  def solve(input):\n      # 1. handle edge case\n      # 2. main logic\n      # 3. return result",
            f"Try writing it step by step:\n  result = []\n  for item in collection:\n      # what do you do with item?\n  return result",
            f"The structure you need: initialize → loop/recurse → accumulate → return. Fill in each step one at a time.",
        ],
    ]
    level = min(hint_level, 2)
    return fallbacks[level][min(error_count % 3, 2)]

# ──────────────────────────────────────────────────────────────────────────────
# POST-CLASS REPORT GENERATOR
# ──────────────────────────────────────────────────────────────────────────────

async def generate_report(session_id: str, db: Session) -> dict:
    sess = db.query(DBSession).filter_by(id=session_id).first()
    students_list = db.query(DBStudent).filter_by(session_id=session_id).all()

    if not students_list:
        return {"error": "No students in session"}

    scores = [s.understanding for s in students_list]
    avg    = round(sum(scores) / len(scores), 1) if scores else 0
    flagged = [s for s in students_list if s.flagged]
    struggling = [s for s in students_list if understanding_label(s.understanding) in ("struggling","critical")]
    top = sorted(students_list, key=lambda s: s.understanding, reverse=True)

    # per-student profile
    profiles = []
    for s in students_list:
        profiles.append({
            "name":           s.name,
            "understanding":  s.understanding,
            "status":         understanding_label(s.understanding),
            "tasksCompleted": s.tasks_completed,
            "hintCount":      s.hint_count,
            "pasteCount":     s.paste_count,
            "idleSeconds":    s.idle_seconds,
            "flagged":        s.flagged,
            "riskIndicators": _risk_indicators(s),
        })

    # AI narrative summary
    summary = await _ai_summary(sess, profiles, avg) if AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_KEY else _static_summary(avg, struggling, flagged)

    return {
        "sessionId":     session_id,
        "sessionName":   sess.name if sess else "",
        "totalStudents": len(students_list),
        "avgUnderstanding": avg,
        "topPerformer":  top[0].name if top else "—",
        "needsFollowUp": [s.name for s in struggling],
        "integrityFlags":[s.name for s in flagged],
        "profiles":      profiles,
        "summary":       summary,
        "generatedAt":   datetime.utcnow().isoformat(),
    }


def _risk_indicators(s: DBStudent) -> list[str]:
    risks = []
    if s.flagged:           risks.append("Large paste event detected")
    if s.idle_seconds > 240:risks.append(f"Extended idle time ({s.idle_seconds}s)")
    if s.hint_count > 5:    risks.append(f"High hint dependency ({s.hint_count} hints)")
    if s.error_count > 10:  risks.append(f"Repeated errors ({s.error_count})")
    return risks


async def _ai_summary(sess, profiles, avg) -> str:
    prompt = (
        f"Session: {sess.name if sess else 'Unknown'}\n"
        f"Class average understanding: {avg}%\n"
        f"Student profiles: {json.dumps(profiles[:10], indent=2)}\n\n"
        "Write a 3-4 sentence post-class summary for the teacher. "
        "Highlight which topics caused confusion, name students who need follow-up, "
        "and note any academic integrity concerns. Be direct and professional."
    )
    try:
        url = (
            f"{AZURE_OPENAI_ENDPOINT.rstrip('/')}/openai/deployments/"
            f"{AZURE_OPENAI_DEPLOY}/chat/completions?api-version={AZURE_API_VERSION}"
        )
        headers = {"api-key": AZURE_OPENAI_KEY, "Content-Type": "application/json"}
        body = {
            "messages": [
                {"role": "system", "content": "You are a concise academic report generator."},
                {"role": "user",   "content": prompt},
            ],
            "max_tokens": 300,
        }
        async with aiohttp.ClientSession() as s:
            async with s.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.warning(f"AI summary error: {e}")
        return _static_summary(avg, [], [])


def _static_summary(avg, struggling, flagged) -> str:
    parts = [f"The class achieved an average understanding score of {avg}%."]
    if struggling:
        names = ", ".join(s.name for s in struggling[:3])
        parts.append(f"{names} showed signs of struggle and would benefit from a follow-up session.")
    if flagged:
        names = ", ".join(s.name for s in flagged[:3])
        parts.append(f"Academic integrity flags were raised for {names} — please review their submissions.")
    if avg >= 70:
        parts.append("Overall the class performed well. Consider increasing task complexity in the next session.")
    else:
        parts.append("Consider revisiting the core concepts at the start of the next session.")
    return " ".join(parts)

# ──────────────────────────────────────────────────────────────────────────────
# FASTAPI APP
# ──────────────────────────────────────────────────────────────────────────────

app = FastAPI(title="EduPulse API", version="1.0.0")

# Serve static files (HTML, JS, CSS)
if STATIC.exists():
    app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def root():
    f = STATIC / "index.html"
    if f.exists(): return FileResponse(f)
    return JSONResponse({"status": "EduPulse API running", "docs": "/docs"})


@app.get("/{page}.html")
async def serve_page(page: str):
    f = STATIC / f"{page}.html"
    if f.exists(): return FileResponse(f)
    raise HTTPException(404)


@app.get("/worker.js")
async def serve_worker():
    f = STATIC / "worker.js"
    if f.exists(): return FileResponse(f, media_type="application/javascript")
    raise HTTPException(404)

# ──────────────────────────────────────────────────────────────────────────────
# REST ENDPOINTS
# ──────────────────────────────────────────────────────────────────────────────

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _gen_session_id() -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


from fastapi import Depends

@app.post("/api/sessions")
async def create_session(body: dict, db: Session = Depends(get_db)):
    """Teacher creates a new session."""
    name      = body.get("name", "Unnamed Session")
    task_desc = body.get("taskDesc", "")
    sid = _gen_session_id()
    while db.query(DBSession).filter_by(id=sid).first():
        sid = _gen_session_id()
    sess = DBSession(id=sid, name=name, task_desc=task_desc)
    db.add(sess)
    db.commit()
    log.info(f"Session created: {sid} — {name}")
    return {"sessionId": sid, "name": name}


@app.get("/api/sessions/{session_id}")
async def get_session(session_id: str, db: Session = Depends(get_db)):
    sess = db.query(DBSession).filter_by(id=session_id).first()
    if not sess: raise HTTPException(404, "Session not found")
    students_list = db.query(DBStudent).filter_by(session_id=session_id, active=True).all()
    return {
        "sessionId": sess.id,
        "name":      sess.name,
        "taskDesc":  sess.task_desc,
        "active":    sess.active,
        "students":  [student_to_dict(s) for s in students_list],
    }


@app.post("/api/sessions/{session_id}/end")
async def end_session(session_id: str, db: Session = Depends(get_db)):
    sess = db.query(DBSession).filter_by(id=session_id).first()
    if not sess: raise HTTPException(404)
    sess.active   = False
    sess.ended_at = datetime.utcnow()
    db.commit()
    report = await generate_report(session_id, db)
    await broadcast_teacher(session_id, {"type": "SESSION_ENDED", "report": report})
    return report


@app.get("/api/sessions/{session_id}/report")
async def get_report(session_id: str, db: Session = Depends(get_db)):
    return await generate_report(session_id, db)


@app.get("/api/sessions/{session_id}/students")
async def get_students(session_id: str, db: Session = Depends(get_db)):
    rows = db.query(DBStudent).filter_by(session_id=session_id, active=True).all()
    return [student_to_dict(s) for s in rows]

# ──────────────────────────────────────────────────────────────────────────────
# WEBSOCKET  /ws/{role}/{session_id}/{client_id}
# role = "teacher" | "student"
# ──────────────────────────────────────────────────────────────────────────────

@app.websocket("/ws/{role}/{session_id}/{client_id}")
async def websocket_endpoint(ws: WebSocket, role: str, session_id: str, client_id: str):
    await ws.accept()
    db = SessionLocal()

    try:
        if role == "teacher":
            await _handle_teacher(ws, session_id, client_id, db)
        elif role == "student":
            await _handle_student(ws, session_id, client_id, db)
        else:
            await ws.close(code=4000)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.error(f"WS error [{role}/{session_id}/{client_id}]: {e}")
    finally:
        # cleanup
        teachers[session_id].pop(client_id, None)
        students_ws[session_id].pop(client_id, None)
        # mark student inactive
        if role == "student":
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if s:
                s.active = False
                db.commit()
            await broadcast_roster(session_id, db)
        db.close()
        log.info(f"WS closed [{role}/{session_id}/{client_id}]")


async def _handle_teacher(ws: WebSocket, session_id: str, client_id: str, db: Session):
    sess = db.query(DBSession).filter_by(id=session_id).first()
    if not sess:
        await ws.send_json({"type": "ERROR", "msg": "Session not found"})
        await ws.close()
        return

    teachers[session_id][client_id] = ws
    log.info(f"Teacher joined: {session_id}")

    # send current roster immediately
    await broadcast_roster(session_id, db)
    await ws.send_json({"type": "CONNECTED", "role": "teacher", "sessionId": session_id, "sessionName": sess.name})

    while True:
        data = await ws.receive_json()
        msg_type = data.get("type")

        if msg_type == "SEND_HINT":
            # Teacher manually sends hint to a specific student
            student_id = data.get("studentId")
            s = db.query(DBStudent).filter_by(id=student_id).first()
            if s:
                hint = await generate_hint(
                    task_desc=sess.task_desc, frustration_text="",
                    hint_level=s.hint_level, student_name=s.name,
                    error_count=s.error_count, idle_seconds=s.idle_seconds,
                )
                await send_student(session_id, student_id, {"type": "HINT", "hint": hint, "level": s.hint_level})

        elif msg_type == "BROADCAST_MSG":
            # Teacher broadcasts a message to all students
            text = data.get("text", "")
            for sid in list(students_ws[session_id].keys()):
                await send_student(session_id, sid, {"type": "TEACHER_MSG", "text": text})


async def _handle_student(ws: WebSocket, session_id: str, client_id: str, db: Session):
    sess = db.query(DBSession).filter_by(id=session_id).first()
    if not sess or not sess.active:
        await ws.send_json({"type": "ERROR", "msg": "Session not found or ended"})
        await ws.close()
        return

    students_ws[session_id][client_id] = ws

    # Upsert student record
    student = db.query(DBStudent).filter_by(id=client_id).first()
    if not student:
        await ws.send_json({"type": "ERROR", "msg": "Student not registered — join via REST first"})
        return

    student.active    = True
    student.last_seen = datetime.utcnow()
    db.commit()

    await ws.send_json({
        "type":      "CONNECTED",
        "role":      "student",
        "sessionId": session_id,
        "taskDesc":  sess.task_desc,
    })
    await broadcast_roster(session_id, db)
    log.info(f"Student WS connected: {student.name} ({client_id})")

    # hint auto-trigger state
    last_hint_ts  = 0.0
    HINT_COOLDOWN = 90   # seconds between auto-hints

    while True:
        data = await ws.receive_json()
        msg_type = data.get("type")

        # ── TELEMETRY ────────────────────────────────────────────────────────
        if msg_type == "TELEMETRY":
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if not s: break

            s.idle_seconds    = data.get("idleSeconds",    s.idle_seconds)
            s.error_count     = data.get("errorCount",     s.error_count)
            s.paste_count     = data.get("pasteCount",     s.paste_count)
            s.tasks_completed = data.get("tasksCompleted", s.tasks_completed)
            s.progress        = data.get("progress",       s.progress)
            s.last_seen       = datetime.utcnow()

            s.understanding = calc_understanding(
                progress=s.progress,
                error_count=s.error_count,
                hint_count=s.hint_count,
                idle_seconds=s.idle_seconds,
                tasks_completed=s.tasks_completed,
            )
            db.commit()

            # confusion spike tracking
            if s.idle_seconds >= CONFUSION_IDLE_SECS:
                stuck_at[session_id][client_id] = time.time()
            else:
                stuck_at[session_id].pop(client_id, None)

            await check_confusion_spike(session_id, db)

            # push score back to student
            await ws.send_json({
                "type":          "SCORE_UPDATE",
                "understanding": s.understanding,
                "status":        understanding_label(s.understanding),
            })

            # auto-hint trigger: idle + errors + cooldown
            now = time.time()
            auto_trigger = (
                s.idle_seconds >= 120 and
                s.error_count >= 3 and
                now - last_hint_ts > HINT_COOLDOWN and
                s.hint_level < 3
            )
            if auto_trigger:
                last_hint_ts = now
                s.hint_count += 1
                s.hint_level  = min(s.hint_level + 1, 2)
                db.commit()
                hint = await generate_hint(
                    task_desc=sess.task_desc,
                    frustration_text="",
                    hint_level=s.hint_level - 1,
                    student_name=s.name,
                    error_count=s.error_count,
                    idle_seconds=s.idle_seconds,
                )
                await ws.send_json({"type": "HINT", "hint": hint, "level": s.hint_level - 1})
                db_event(db, session_id, client_id, "HINT", {"level": s.hint_level-1, "auto": True})
                await broadcast_teacher(session_id, {
                    "type": "STUDENT_EVENT",
                    "event": "HINT_AUTO",
                    "studentId": client_id,
                    "studentName": s.name,
                    "level": s.hint_level - 1,
                })

            # broadcast updated roster every tick
            await broadcast_roster(session_id, db)

        # ── PASTE EVENT ──────────────────────────────────────────────────────
        elif msg_type == "PASTE":
            chars = data.get("chars", 0)
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if not s: continue

            s.paste_count += 1
            if chars > 120:
                s.flagged = True
                db.commit()
                db_event(db, session_id, client_id, "PASTE", {"chars": chars, "flagged": True})
                await broadcast_teacher(session_id, {
                    "type": "STUDENT_EVENT",
                    "event": "PASTE_FLAG",
                    "studentId": client_id,
                    "studentName": s.name,
                    "chars": chars,
                })
                await broadcast_roster(session_id, db)
            else:
                db.commit()

        # ── HINT REQUEST (manual) ────────────────────────────────────────────
        elif msg_type == "HINT_REQUEST":
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if not s: continue

            now = time.time()
            if now - last_hint_ts < HINT_COOLDOWN / 2:
                await ws.send_json({"type": "HINT_COOLDOWN", "wait": int(HINT_COOLDOWN/2 - (now-last_hint_ts))})
                continue

            last_hint_ts = now
            frustration  = data.get("frustrationText", "")
            s.hint_count += 1
            s.hint_level  = min(s.hint_level + 1, 2)
            db.commit()

            hint = await generate_hint(
                task_desc=sess.task_desc,
                frustration_text=frustration,
                hint_level=s.hint_level - 1,
                student_name=s.name,
                error_count=s.error_count,
                idle_seconds=s.idle_seconds,
            )
            await ws.send_json({"type": "HINT", "hint": hint, "level": s.hint_level - 1})
            db_event(db, session_id, client_id, "HINT", {"level": s.hint_level-1, "manual": True, "text": frustration})

            await broadcast_teacher(session_id, {
                "type": "STUDENT_EVENT",
                "event": "HINT_REQUEST",
                "studentId": client_id,
                "studentName": s.name,
                "level": s.hint_level - 1,
            })

        # ── TASK COMPLETE ────────────────────────────────────────────────────
        elif msg_type == "TASK_COMPLETE":
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if not s: continue

            task_id = data.get("taskId", 0)
            s.tasks_completed = data.get("tasksCompleted", s.tasks_completed)
            s.progress        = data.get("progress", s.progress)
            s.understanding   = calc_understanding(
                progress=s.progress, error_count=s.error_count,
                hint_count=s.hint_count, idle_seconds=s.idle_seconds,
                tasks_completed=s.tasks_completed,
            )
            db.commit()
            db_event(db, session_id, client_id, "TASK_COMPLETE", {"taskId": task_id})

            await broadcast_teacher(session_id, {
                "type": "STUDENT_EVENT",
                "event": "TASK_COMPLETE",
                "studentId": client_id,
                "studentName": s.name,
                "taskId": task_id,
            })
            await broadcast_roster(session_id, db)

        # ── CONFUSION REPORT (manual "I'm confused") ─────────────────────────
        elif msg_type == "CONFUSION_REPORT":
            s = db.query(DBStudent).filter_by(id=client_id).first()
            if s:
                stuck_at[session_id][client_id] = time.time()
                db_event(db, session_id, client_id, "CONFUSION", {"text": data.get("text","")})
                await broadcast_teacher(session_id, {
                    "type": "STUDENT_EVENT",
                    "event": "CONFUSION_REPORT",
                    "studentId": client_id,
                    "studentName": s.name,
                    "text": data.get("text",""),
                })


def db_event(db: Session, session_id: str, student_id: str, kind: str, payload: dict):
    db.add(DBEvent(session_id=session_id, student_id=student_id, kind=kind, payload=json.dumps(payload)))
    db.commit()


# ──────────────────────────────────────────────────────────────────────────────
# STUDENT REGISTRATION  (called before WS join)
# ──────────────────────────────────────────────────────────────────────────────

@app.post("/api/sessions/{session_id}/join")
async def student_join(session_id: str, body: dict, db: Session = Depends(get_db)):
    sess = db.query(DBSession).filter_by(id=session_id, active=True).first()
    if not sess:
        raise HTTPException(404, "Session not found or has ended")

    student_id = body.get("studentId")
    name       = body.get("name", "Anonymous")
    color      = body.get("color", "#1a7a6e")

    if not student_id:
        raise HTTPException(400, "studentId required")

    existing = db.query(DBStudent).filter_by(id=student_id).first()
    if existing:
        existing.active    = True
        existing.last_seen = datetime.utcnow()
        db.commit()
        return {"ok": True, "studentId": student_id, "taskDesc": sess.task_desc}

    student = DBStudent(
        id=student_id, session_id=session_id,
        name=name, color=color,
    )
    db.add(student)
    db.commit()
    log.info(f"Student registered: {name} ({student_id}) → session {session_id}")
    return {"ok": True, "studentId": student_id, "taskDesc": sess.task_desc}
