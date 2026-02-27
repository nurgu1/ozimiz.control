# EduPulse — Real-Time Classroom Intelligence
## Full-Stack Setup Guide

---

## What's in this project

```
edupulse/
├── server.py           ← FastAPI backend (WebSockets + REST + SQLite)
├── requirements.txt    ← Python dependencies
├── start.sh            ← One-command startup script
├── .env.example        ← Azure OpenAI config template
├── edupulse.db         ← SQLite database (auto-created on first run)
└── static/
    ├── index.html      ← Landing page (animated showcase)
    ├── teacher.html    ← Teacher dashboard (live session management)
    ├── student.html    ← Student workspace (code editor + hint UI)
    └── worker.js       ← SharedWorker WebSocket bridge
```

---

## Quick Start (5 minutes)

### 1. Prerequisites
- Python 3.10+
- pip

### 2. Install dependencies
```bash
cd edupulse
pip install -r requirements.txt
```

### 3. Configure Azure OpenAI (optional — works without it)
```bash
cp .env.example .env
# Edit .env and add your Azure OpenAI credentials
```
> **Without an Azure key:** The system uses smart built-in fallback hints. Everything else works fully — WebSockets, database, real-time updates, scoring, paste detection, confusion detection.

### 4. Start the server
```bash
./start.sh
# or manually:
uvicorn server:app --host 0.0.0.0 --port 8000 --reload
```

### 5. Demo with two browser windows
1. Open `http://localhost:8000/teacher.html` → **Create a session**
2. Note the 6-character Session ID (e.g. `ABC123`)
3. Open `http://localhost:8000/student.html` in another tab/window
4. Enter the Session ID and your name → **Join**
5. Watch the teacher dashboard update in real time

---

## Architecture

```
Browser (teacher.html)          Browser (student.html)
        │                               │
        │   SharedWorker (worker.js)    │   SharedWorker (worker.js)
        │          │                    │          │
        └──────────┼────────────────────┘          │
                   │  WebSocket /ws/teacher/...    │  WebSocket /ws/student/...
                   │                               │
              ┌────▼───────────────────────────────▼────┐
              │           FastAPI  (server.py)           │
              │                                          │
              │  ┌─────────────┐  ┌──────────────────┐  │
              │  │  REST API   │  │  WebSocket Hub   │  │
              │  │  /api/*     │  │  Broadcaster     │  │
              │  └──────┬──────┘  └────────┬─────────┘  │
              │         │                  │             │
              │  ┌──────▼──────────────────▼──────────┐  │
              │  │         SQLite (sqlalchemy)          │  │
              │  │  sessions | students | events        │  │
              │  └─────────────────────────────────────┘  │
              │                                          │
              │  ┌──────────────────────────────────┐   │
              │  │     Azure OpenAI (aiohttp)        │   │
              │  │   Hint Engine + Report Generator  │   │
              │  └──────────────────────────────────┘   │
              └──────────────────────────────────────────┘
```

---

## REST API Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/sessions` | Create session `{name, taskDesc}` |
| `GET`  | `/api/sessions/{id}` | Get session + students |
| `POST` | `/api/sessions/{id}/join` | Register student `{studentId, name}` |
| `POST` | `/api/sessions/{id}/end` | End session + generate report |
| `GET`  | `/api/sessions/{id}/report` | Get post-class report |
| `GET`  | `/api/sessions/{id}/students` | Get all students |

Full interactive docs: `http://localhost:8000/docs`

---

## WebSocket Message Protocol

### Client → Server

| Type | Fields | Description |
|------|--------|-------------|
| `TELEMETRY` | `idleSeconds, errorCount, pasteCount, progress, tasksCompleted` | Sent every 5s |
| `PASTE` | `chars` | Triggered on paste event |
| `HINT_REQUEST` | `taskId, frustrationText` | Manual hint request |
| `TASK_COMPLETE` | `taskId, tasksCompleted, progress` | Task submitted |
| `CONFUSION_REPORT` | `text` | Student clicked "I'm Confused" |

### Server → Client

| Type | Fields | Description |
|------|--------|-------------|
| `CONNECTED` | `role, sessionId` | Connection confirmed |
| `ROSTER` | `students[]` | Full student list snapshot |
| `STUDENT_EVENT` | `event, studentId, studentName, ...` | Activity update |
| `HINT` | `hint, level` | AI-generated hint |
| `SCORE_UPDATE` | `understanding, status` | Per-student score update |
| `CONFUSION_SPIKE` | `count, names, text` | Class-wide alert |
| `SESSION_ENDED` | `report` | Session closed + report |

---

## Understanding Score Formula

```
Score = (Progress × 0.4) + (Accuracy × 0.3) - (HintPenalty × 0.2) - (IdlePenalty × 0.1)

Where:
  Progress     = tasksCompleted / totalTasks
  Accuracy     = max(0, 1 - errorCount × 0.08)
  HintPenalty  = min(1, hintCount × 0.15)
  IdlePenalty  = min(1, idleSeconds / 300)

Status:
  ≥ 65% → On Track (green)
  ≥ 35% → Struggling (amber)
  < 35% → Critical (red)
```

---

## Academic Integrity Detection

- **Paste threshold:** > 120 characters in a single paste → flagged
- **Flag effect:** Teacher dashboard shows red indicator, alert fires, event logged to DB
- **No automatic action** — teacher reviews and decides

---

## Confusion Spike Detection

- Triggered when ≥ 3 students have been idle ≥ 90 seconds within the same 120-second window
- Teacher receives a real-time alert with the affected students' names
- Resets after the window passes

---

## AI Hint Engine (Azure OpenAI)

**Trigger conditions (auto):**
- Idle ≥ 120 seconds AND
- ≥ 3 errors AND
- 90 second cooldown between hints AND
- hint level < 3

**Progressive levels:**
1. **Concept hint** — explains the idea, no code
2. **Structural hint** — describes the approach, mentions relevant constructs
3. **Partial solution** — pseudocode or skeleton only

**Without Azure key:** Uses built-in context-aware fallback hints. Safe for demo.

---

## Database Schema (SQLite)

**sessions** — session lifecycle and task description  
**students** — live metrics per student, updated on every telemetry tick  
**events** — immutable event log (TELEMETRY, PASTE, HINT, TASK_COMPLETE, CONFUSION)

The database persists across server restarts. To reset: `rm edupulse.db`

---

## Hackathon Demo Tips

1. **Teacher laptop** → open `teacher.html`, create session
2. **Student phones/laptops** → open `student.html`, join with session ID
3. To trigger paste detection → paste any 200+ char block of code
4. To trigger auto-hint → stay idle for 2 min (or lower threshold in server.py)
5. To trigger confusion spike → have 3+ students idle simultaneously
6. Click **End Session** → see the AI-generated report

---

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AZURE_OPENAI_ENDPOINT` | `""` | Your Azure OpenAI endpoint URL |
| `AZURE_OPENAI_KEY` | `""` | Your API key |
| `AZURE_OPENAI_DEPLOYMENT` | `gpt-4o` | Deployment name |
