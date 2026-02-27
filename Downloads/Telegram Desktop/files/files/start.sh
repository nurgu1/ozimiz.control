#!/usr/bin/env bash
# EduPulse — Start Backend
# Usage: ./start.sh

set -e
cd "$(dirname "$0")"

# Load .env if it exists
if [ -f .env ]; then
  export $(grep -v '^#' .env | xargs)
  echo "✓ Loaded .env"
fi

# Install dependencies if needed
if ! python3 -c "import fastapi" 2>/dev/null; then
  echo "Installing dependencies..."
  pip install -r requirements.txt
fi

echo ""
echo "╔══════════════════════════════════════════════════╗"
echo "║          EduPulse — Classroom Intelligence        ║"
echo "╚══════════════════════════════════════════════════╝"
echo ""
echo "  Backend:   http://localhost:8000"
echo "  Teacher:   http://localhost:8000/teacher.html"
echo "  Student:   http://localhost:8000/student.html"
echo "  API docs:  http://localhost:8000/docs"
echo ""
echo "  Open two browser windows:"
echo "  → teacher.html  (create a session)"
echo "  → student.html  (join with the session ID)"
echo ""

uvicorn server:app --host 0.0.0.0 --port 8000 --reload
