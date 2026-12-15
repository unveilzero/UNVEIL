// UNVEIL Floor: a read-only view of the person's own agent runs, scheduled
// tasks and the approvals that wait for them. It polls /api/floor/status and
// reads a live run through the existing /api/chat/resume stream.
// It changes nothing. A person answers an approval in the chat of that run.
import { consoleLine, timeLeft } from './unveilFloorConsole.js';

const POLL_MS = 15000;
let floorOpen = false;
let stream = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function button(label, onClick) {
  const node = el('button', 'unveil-floor-action', label);
  node.type = 'button';
  node.addEventListener('click', onClick);
  return node;
}

function section(title, rows, emptyText) {
  const box = el('section', 'unveil-floor-section');
  box.appendChild(el('h3', 'unveil-floor-section-title', title));
  if (!rows.length) box.appendChild(el('div', 'unveil-floor-empty', emptyText));
  rows.forEach((row) => box.appendChild(row));
  return box;
}

function row(state, title, detail, actions) {
  const node = el('div', 'unveil-floor-row');
  node.dataset.state = state;
  node.appendChild(el('span', 'unveil-floor-dot'));
  const words = el('div', 'unveil-floor-row-words');
  words.appendChild(el('div', 'unveil-floor-row-title', title));
  words.appendChild(el('div', 'unveil-floor-row-detail', detail));
  node.appendChild(words);
  actions.forEach((action) => node.appendChild(action));
  return node;
}

function whenText(utcText) {
  return utcText ? new Date(utcText).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'not set';
}

function stopStream() {
  if (stream) stream.close();
  stream = null;
}

// Show the tool calls of one running agent. The stream replays the run from its start.
function watch(consoleBox, run) {
  stopStream();
  consoleBox.replaceChildren(el('h3', 'unveil-floor-section-title', 'Console: ' + run.name));
  const add = (kind, text) => {
    const line = el('div', 'unveil-floor-line', text);
    line.dataset.kind = kind;
    consoleBox.appendChild(line);
    line.scrollIntoView({ block: 'nearest' });
  };
  const source = new EventSource('/api/chat/resume/' + encodeURIComponent(run.session_id));
  stream = source;
  const end = (kind, text) => { add(kind, text); source.close(); if (stream === source) stream = null; };
  source.onmessage = (message) => {
    if (message.data === '[DONE]') { end('round', 'The run ended.'); return; }
    let event = null;
    try { event = JSON.parse(message.data); } catch (_) { add('failed', 'One line of the stream could not be read.'); return; }
    const line = consoleLine(event);
    if (line) add(line.kind, line.text);
  };
  source.onerror = () => end('failed', 'The stream closed. The run ended or the connection was lost.');
}

function render(lists, consoleBox, report, close) {
  if (!report) {
    lists.replaceChildren(el('div', 'unveil-floor-empty', 'The Floor status could not be read.'));
    return;
  }
  const openChat = (sessionId) => () => { close(); window.sessionModule.selectSession(sessionId); };
  const approvals = report.approvals.map((item) => row('waiting',
    item.tool + (item.effects.length ? ' (' + item.effects.join(', ') + ')' : ''),
    (item.session_name || 'No chat') + ' · ' + timeLeft(item.expires_at - report.now),
    item.session_id ? [button('Open chat to answer', openChat(item.session_id))] : []));
  const runs = report.runs.map((run) => row(run.status, run.name, run.model + ' · ' + run.status,
    (run.status === 'running' ? [button('Console', () => watch(consoleBox, run))] : [])
      .concat(button('Open chat', openChat(run.session_id)))));
  const tasks = report.tasks.map((task) => row(task.status, task.name,
    task.status + ' · next run: ' + whenText(task.next_run) + ' · last run: ' + whenText(task.last_run), []));
  lists.replaceChildren(
    section('Needs you', approvals, 'No approval waits for you.'),
    section('Agent runs', runs, 'No agent run is in memory.'),
    section('Scheduled tasks', tasks, 'No scheduled task is active or paused.'),
  );
}

function mount() {
  const header = document.querySelector('.sidebar-header');
  if (!header || document.getElementById('unveil-floor-btn')) return;
  const opener = el('button', 'unveil-floor-btn');
  opener.id = 'unveil-floor-btn';
  opener.type = 'button';
  opener.setAttribute('aria-haspopup', 'dialog');
  opener.appendChild(el('span', null, 'Floor'));
  const count = el('span', 'unveil-floor-count');
  opener.appendChild(count);
  header.appendChild(opener);
  // On phones the sidebar is closed by default, so a waiting approval is also
  // shown as a small count that stays on screen.
  const mini = el('button', 'unveil-floor-mini');
  mini.id = 'unveil-floor-mini';
  mini.type = 'button';
  mini.hidden = true;
  document.body.appendChild(mini);

  const floor = el('div', 'unveil-floor');
  floor.id = 'unveil-floor';
  floor.setAttribute('role', 'dialog');
  floor.setAttribute('aria-modal', 'true');
  floor.setAttribute('aria-label', 'Floor');
  floor.hidden = true;
  const bar = el('div', 'unveil-floor-bar');
  bar.appendChild(el('h2', 'unveil-floor-title', 'Floor'));
  bar.appendChild(el('span', 'unveil-floor-note', 'Read only. You answer an approval in its chat.'));
  const lists = el('div', 'unveil-floor-lists');
  const consoleBox = el('div', 'unveil-floor-console');
  const close = () => { floorOpen = false; floor.hidden = true; stopStream(); };
  bar.appendChild(button('Close', close));
  floor.append(bar, lists, consoleBox);
  document.body.appendChild(floor);

  const poll = async () => {
    let report = null;
    try {
      const response = await fetch('/api/floor/status', { credentials: 'same-origin', cache: 'no-store' });
      if (response.ok) report = await response.json();
    } catch (_) { /* shown as "could not be read" */ }
    const waiting = report ? report.approvals.length : 0;
    count.textContent = report ? (waiting ? String(waiting) : '') : '?';
    opener.title = report ? waiting + ' approvals wait for you.' : 'The Floor status could not be read.';
    mini.hidden = !waiting;
    mini.textContent = String(waiting);
    mini.setAttribute('aria-label', waiting + ' approvals wait for you. Open the Floor.');
    if (floorOpen) render(lists, consoleBox, report, close);
  };
  const open = () => {
    floorOpen = true;
    floor.hidden = false;
    consoleBox.replaceChildren(el('div', 'unveil-floor-empty', 'Choose Console on a running agent to read its tool calls.'));
    poll();
  };
  opener.addEventListener('click', open);
  mini.addEventListener('click', open);
  document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && floorOpen) close(); });

  poll();
  setInterval(() => { if (!document.hidden) poll(); }, POLL_MS);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
else mount();
