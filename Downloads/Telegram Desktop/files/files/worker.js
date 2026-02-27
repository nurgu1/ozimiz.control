/**
 * EduPulse — SharedWorker WebSocket Bridge
 * ==========================================
 * Runs once per browser origin, shared between teacher.html and student.html tabs.
 * Proxies all messages to/from the real FastAPI WebSocket backend.
 *
 * Message protocol (postMessage to/from worker):
 *   → { type: 'TEACHER_JOIN',   sessionId, clientId }
 *   → { type: 'STUDENT_JOIN',   sessionId, studentId, name, color }
 *   → { type: 'TELEMETRY',      sessionId, studentId, ...metrics }
 *   → { type: 'PASTE',          sessionId, studentId, chars }
 *   → { type: 'HINT_REQUEST',   sessionId, studentId, taskId, frustrationText }
 *   → { type: 'TASK_COMPLETE',  sessionId, studentId, taskId, tasksCompleted, progress }
 *   → { type: 'CONFUSION_REPORT', sessionId, studentId, text }
 *   ← all server messages forwarded verbatim to the port that sent them
 */

const WS_BASE = (() => {
  // Works for localhost dev; update for production
  const proto = self.location.protocol === 'https:' ? 'wss' : 'ws';
  return `${proto}://${self.location.host}`;
})();

// { sessionId+clientId → { ws: WebSocket, ports: Set<MessagePort> } }
const connections = new Map();

self.onconnect = function (e) {
  const port = e.ports[0];
  port.start();

  port.onmessage = function (ev) {
    const msg = ev.data;
    if (!msg || !msg.type) return;

    const { type, sessionId } = msg;

    if (type === 'TEACHER_JOIN') {
      const key = `teacher:${sessionId}:${msg.clientId}`;
      openWS(key, `teacher`, sessionId, msg.clientId, port);

    } else if (type === 'STUDENT_JOIN') {
      const key = `student:${sessionId}:${msg.studentId}`;
      openWS(key, `student`, sessionId, msg.studentId, port);

    } else {
      // Forward outgoing message to the appropriate WS
      const role = type.startsWith('TELEMETRY') || type.startsWith('PASTE') ||
                   type.startsWith('HINT') || type.startsWith('TASK') ||
                   type.startsWith('CONFUSION') ? 'student' : 'teacher';
      const clientId = msg.studentId || msg.clientId || '';
      const key = `${role}:${sessionId}:${clientId}`;
      const conn = connections.get(key);
      if (conn && conn.ws.readyState === WebSocket.OPEN) {
        conn.ws.send(JSON.stringify(msg));
      } else {
        // Queue if not yet open
        if (conn) {
          conn.queue = conn.queue || [];
          conn.queue.push(JSON.stringify(msg));
        }
      }
    }
  };
};

function openWS(key, role, sessionId, clientId, port) {
  // Re-use existing connection if alive
  if (connections.has(key)) {
    const conn = connections.get(key);
    conn.ports.add(port);
    if (conn.ws.readyState === WebSocket.OPEN) {
      port.postMessage({ type: 'CONNECTED', role, sessionId });
    }
    return;
  }

  const url = `${WS_BASE}/ws/${role}/${sessionId}/${clientId}`;
  const ws  = new WebSocket(url);
  const conn = { ws, ports: new Set([port]), queue: [] };
  connections.set(key, conn);

  ws.onopen = () => {
    log(`WS open [${key}]`);
    // flush queued messages
    for (const m of conn.queue) ws.send(m);
    conn.queue = [];
  };

  ws.onmessage = (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    // forward to all listening ports
    for (const p of conn.ports) {
      try { p.postMessage(data); } catch { conn.ports.delete(p); }
    }
  };

  ws.onerror = (err) => {
    log(`WS error [${key}]`);
    broadcast(conn, { type: 'WS_ERROR', key });
  };

  ws.onclose = (ev) => {
    log(`WS closed [${key}] code=${ev.code}`);
    connections.delete(key);
    broadcast(conn, { type: 'WS_CLOSED', code: ev.code });
    // Auto-reconnect for students (not teachers)
    if (role === 'student' && ev.code !== 1000) {
      setTimeout(() => openWS(key, role, sessionId, clientId, port), 3000);
    }
  };
}

function broadcast(conn, msg) {
  for (const p of conn.ports) {
    try { p.postMessage(msg); } catch { conn.ports.delete(p); }
  }
}

function log(msg) {
  // self.console is available in workers
  console.log(`[EduPulse Worker] ${msg}`);
}
