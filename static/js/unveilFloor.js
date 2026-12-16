// UNVEIL Floor: a read-only view of the person's own agent runs, scheduled
// tasks and the approvals that wait for them. It polls /api/floor/status and
// reads a live run through the existing /api/chat/resume stream.
// The village shows each agent as a figure that walks between its room, the
// outside source it reads, the guard gate and the hall where approvals wait.
// A path from a room to a source grows with each read. A tap on a room shows
// the history of its run.
// It changes nothing. A person answers an approval in the chat of that run.
import { consoleLine, historyLines, timeLeft } from './unveilFloorConsole.js';
import { streetPath, villageLayout } from './unveilFloorVillage.js';

const OPEN_POLL_MS = 3000;
const CLOSED_POLLS_SKIPPED = 4;
const WALK_MS_PER_UNIT = 75;
const SVG = 'http://www.w3.org/2000/svg';
const walkers = new Map();
let floorOpen = false;
let stream = null;
let drawnGround = '';
let chosen = null;
// The session id of the room whose run history the console shows, or null.
let house = null;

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

function consoleRow(kind, text) {
  const line = el('div', 'unveil-floor-line', text);
  line.dataset.kind = kind;
  return line;
}

// Mark the room and the paths of the house that the console shows. Its paths go on top of the other paths.
function markHouse(id) {
  house = id;
  document.querySelectorAll('#unveil-floor [data-house]').forEach((node) => {
    const marked = node.dataset.house === house;
    node.dataset.chosen = String(marked);
    if (marked && node.namespaceURI === SVG) node.parentNode.appendChild(node);
  });
}

// Show the history of one run: its counts, its sources and its newest tool calls.
function showHistory(consoleBox, run) {
  stopStream();
  markHouse(run.session_id);
  consoleBox.replaceChildren(el('h3', 'unveil-floor-section-title', 'History: ' + run.name),
    ...historyLines(run).map((line) => consoleRow(line.kind, line.text)));
}

// Show the tool calls of one running agent. The stream replays the run from its start.
function watch(consoleBox, run) {
  stopStream();
  markHouse(null);
  consoleBox.replaceChildren(el('h3', 'unveil-floor-section-title', 'Console: ' + run.name));
  const add = (kind, text) => {
    const line = consoleBox.appendChild(consoleRow(kind, text));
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

// Put a part of the village at its place. The style sheet reads these values.
function place(node, values) {
  Object.entries(values).forEach(([name, value]) => node.style.setProperty('--' + name, String(value)));
  return node;
}

// Move a figure to a point in `ms` milliseconds. The words above it stay inside the village box.
function stand(walker, point, ms) {
  walker.node.dataset.face = point.x < walker.x ? 'left' : 'right';
  walker.node.dataset.side = point.x < 35 ? 'left' : point.x > 65 ? 'right' : 'middle';
  walker.node.dataset.high = String(point.y < 30);
  walker.x = point.x;
  walker.y = point.y;
  place(walker.node, { x: point.x, y: point.y, ms });
}

// Walk a figure along its path, one straight part at a time.
function step(walker) {
  const next = walker.path.shift();
  walker.node.dataset.walking = String(Boolean(next));
  if (!next) { walker.timer = 0; return; }
  const ms = Math.round(Math.hypot(next.x - walker.x, next.y - walker.y) * WALK_MS_PER_UNIT);
  stand(walker, next, ms);
  walker.timer = setTimeout(() => step(walker), ms);
}

function showTip(id) {
  walkers.forEach((walker, key) => { walker.node.dataset.tipped = String(key === id); });
}

function figure(agent, consoleBox) {
  const node = el('button', 'unveil-floor-agent');
  node.type = 'button';
  const body = el('span', 'unveil-floor-figure');
  ['carry', 'head', 'body', 'leg', 'leg'].forEach((part) => body.appendChild(el('span', 'unveil-floor-' + part)));
  const name = el('span', 'unveil-floor-agent-name');
  const tipTitle = el('span', 'unveil-floor-row-title');
  const tipDetail = el('span', 'unveil-floor-tip-detail');
  const tip = el('span', 'unveil-floor-tip');
  tip.append(tipTitle, tipDetail);
  node.append(body, name, tip);
  const walker = { node, name, tipTitle, tipDetail, run: agent.run, x: agent.x, y: agent.y, path: [], timer: 0 };
  node.addEventListener('click', () => {
    chosen = agent.id;
    showTip(chosen);
    if (walker.run.status === 'running') watch(consoleBox, walker.run);
    else showHistory(consoleBox, walker.run);
  });
  stand(walker, agent, 0);
  return walker;
}

// Put each agent of the report in the village. A figure that is there already walks to its new place.
function drawAgents(map, layout, consoleBox) {
  const seen = new Set();
  layout.agents.forEach((agent) => {
    seen.add(agent.id);
    let walker = walkers.get(agent.id);
    if (!walker) {
      walker = figure(agent, consoleBox);
      walkers.set(agent.id, walker);
      map.appendChild(walker.node);
    }
    walker.run = agent.run;
    const node = walker.node;
    node.dataset.slot = agent.slot;
    node.dataset.state = agent.state;
    node.dataset.carry = agent.carry;
    node.setAttribute('aria-label', agent.run.name + ', ' + agent.state + '. Show its console.');
    walker.name.textContent = agent.run.name;
    walker.tipTitle.textContent = agent.tip ? agent.tip.text : '';
    walker.tipDetail.textContent = agent.tip ? agent.tip.sub : '';
    const goal = walker.path.length ? walker.path[walker.path.length - 1] : walker;
    if (goal.x !== agent.x || goal.y !== agent.y) {
      walker.path = streetPath(walker, agent);
      if (!walker.timer) step(walker);
    }
  });
  walkers.forEach((walker, id) => {
    if (seen.has(id)) return;
    clearTimeout(walker.timer);
    walker.node.remove();
    walkers.delete(id);
  });
  showTip(layout.tipped);
}

// The paths from the rooms to the sources. The level of a path sets how wide its line is.
function pathLines(layout) {
  const box = document.createElementNS(SVG, 'svg');
  box.setAttribute('class', 'unveil-floor-paths');
  box.setAttribute('viewBox', '0 0 100 145');
  box.setAttribute('aria-hidden', 'true');
  layout.paths.forEach((path) => {
    const line = document.createElementNS(SVG, 'polyline');
    line.setAttribute('points', path.points.map((point) => point.x + ',' + point.y).join(' '));
    line.dataset.level = path.level;
    line.dataset.slot = path.slot;
    line.dataset.house = path.house;
    box.appendChild(line);
  });
  return box;
}

// The parts of the village that do not walk: the outside, the paths, the gate, the rooms, the board and the hall.
function groundParts(layout, report, lists, consoleBox) {
  const gate = el('div', 'unveil-floor-gate');
  gate.dataset.state = layout.stops ? 'stopped' : 'cleared';
  gate.append(el('span', null, 'Guard gate'), el('span', 'unveil-floor-gate-way'),
    el('span', null, layout.stops ? layout.stops + ' stopped in 10 minutes' : 'each page is checked'));
  const parts = [el('div', 'unveil-floor-outside', 'Outside: the web'), pathLines(layout), gate];
  layout.sources.forEach((source) => parts.push(place(el('div', 'unveil-floor-source', source.name), { x: source.x })));
  layout.rooms.forEach((room) => {
    const node = place(el(room.id ? 'button' : 'div', 'unveil-floor-room'), { x: room.left, y: room.top });
    node.dataset.slot = room.slot;
    node.dataset.side = room.side;
    node.dataset.state = room.id ? (room.busy ? 'busy' : 'quiet') : 'vacant';
    node.appendChild(el('span', 'unveil-floor-room-name', room.id ? room.name : 'Vacant'));
    if (room.id) {
      node.type = 'button';
      node.dataset.house = room.id;
      node.setAttribute('aria-label', 'House of ' + room.name + '. Show the history of its run.');
      node.appendChild(el('span', 'unveil-floor-desk'));
      // The figure of the room holds the run of the newest report.
      node.addEventListener('click', () => showHistory(consoleBox, walkers.get(room.id).run));
    }
    parts.push(node);
  });
  const board = button('Scheduled', () => lists.children[2].scrollIntoView({ block: 'nearest' }));
  board.classList.add('unveil-floor-board');
  board.appendChild(el('span', 'unveil-floor-row-detail', report.tasks.length + ' tasks'));
  const hall = button('Needs you · ' + report.approvals.length, () => lists.children[0].scrollIntoView({ block: 'nearest' }));
  hall.classList.add('unveil-floor-hall');
  hall.dataset.state = report.approvals.length ? 'waiting' : 'clear';
  hall.appendChild(el('span', 'unveil-floor-row-detail', report.approvals.length ? 'tap to answer' : 'nothing waits'));
  parts.push(board, hall);
  if (!layout.agents.length) parts.push(el('div', 'unveil-floor-vacant', 'No agent run is in memory. An agent shows here when a chat or a task runs.'));
  if (layout.notShown) parts.push(el('div', 'unveil-floor-more', layout.notShown + ' more agents are in the list.'));
  return parts;
}

function clearVillage(village) {
  walkers.forEach((walker) => clearTimeout(walker.timer));
  walkers.clear();
  drawnGround = '';
  village.replaceChildren();
}

// Draw the ground again only when the report changes what it shows, so that motion does not start again.
function drawVillage(village, lists, consoleBox, report) {
  if (!village.firstChild) {
    const map = el('div', 'unveil-floor-map');
    map.appendChild(el('div', 'unveil-floor-ground'));
    village.append(el('div', 'unveil-floor-stats'), map);
  }
  const [stats, map] = village.children;
  const layout = villageLayout(report, chosen);
  stats.textContent = 'Agents ' + layout.working + ' of ' + report.runs.length + ' working · Needs you '
    + report.approvals.length + ' · Scheduled ' + report.tasks.length;
  const ground = JSON.stringify([layout.rooms, layout.sources, layout.paths, layout.stops, layout.notShown, report.approvals.length, report.tasks.length]);
  if (ground !== drawnGround) {
    drawnGround = ground;
    map.firstChild.replaceChildren(...groundParts(layout, report, lists, consoleBox));
  }
  drawAgents(map, layout, consoleBox);
  // The history on the screen follows each new report.
  const shown = house && report.runs.find((run) => run.session_id === house);
  if (shown) showHistory(consoleBox, shown);
  else if (house) {
    markHouse(null);
    consoleBox.replaceChildren(el('div', 'unveil-floor-empty', 'UNVEIL no longer holds that run in memory. Open its chat to read it.'));
  }
}

function render(village, lists, consoleBox, report, close) {
  if (!report) {
    house = null;
    clearVillage(village);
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
  drawVillage(village, lists, consoleBox, report);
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
  const village = el('div', 'unveil-floor-village');
  const lists = el('div', 'unveil-floor-lists');
  const consoleBox = el('div', 'unveil-floor-console');
  const close = () => { floorOpen = false; floor.hidden = true; markHouse(null); stopStream(); };
  bar.appendChild(button('Close', close));
  floor.append(bar, village, lists, consoleBox);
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
    if (floorOpen) render(village, lists, consoleBox, report, close);
  };
  const open = () => {
    floorOpen = true;
    floor.hidden = false;
    consoleBox.replaceChildren(el('div', 'unveil-floor-empty', 'Tap an agent in the village to read its tool calls. Tap a house to read the history of its run.'));
    poll();
  };
  opener.addEventListener('click', open);
  mini.addEventListener('click', open);
  document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && floorOpen) close(); });

  poll();
  // The open Floor is read at each turn. The closed Floor is read at each fifth turn, for the count.
  let turn = 0;
  setInterval(() => {
    turn += 1;
    if (!document.hidden && (floorOpen || turn % (CLOSED_POLLS_SKIPPED + 1) === 0)) poll();
  }, OPEN_POLL_MS);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
else mount();
