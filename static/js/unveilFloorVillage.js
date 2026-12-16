// UNVEIL Floor: where each part of the village is, the paths that grow with use, and the words above an agent.
// The village box is 100 units wide and 145 units high. These functions touch
// no page element, so a test can run them without a browser.

import { clip, pathLevel } from './unveilFloorConsole.js';

const ROOM_TOPS = [32, 62, 92];
const ROOM_COUNT = ROOM_TOPS.length * 2;
const DESK_ROW = 18;
const SOURCE_X = [14, 38, 62, 86];
const SOURCE_Y = 19;
const SOURCE_FOOT = 11;
const STREET_X = 50;
const GATE_Y = 27;
const HALL_Y = 127;
const MAX_TIP_CHARS = 70;

// The straight parts of a walk between two places. A walk keeps to the middle
// street, so a figure goes in and out through the gate and the doors.
export function streetPath(from, to) {
  const turns = from.y === to.y ? [to] : [{ x: STREET_X, y: from.y }, { x: STREET_X, y: to.y }, to];
  const path = [];
  let last = from;
  turns.forEach((point) => {
    if (point.x === last.x && point.y === last.y) return;
    path.push({ x: point.x, y: point.y });
    last = point;
  });
  return path;
}

// The words above the head of one agent, or null for an agent that is not running.
function tipOf(run) {
  if (run.status !== 'running') return null;
  if (run.stops) return { text: 'Stopped at the gate', sub: run.stops + ' in the last 10 minutes. The Shield panel has the reason.' };
  if (!run.now) return { text: 'Writing', sub: 'No tool is in use.' };
  const what = run.now.command ? run.now.tool + ': ' + clip(run.now.command, MAX_TIP_CHARS) : run.now.tool;
  if (!run.now.working) return { text: 'Finished a tool', sub: what };
  return run.now.outside
    ? { text: 'Reading an outside source', sub: what }
    : { text: 'Using a tool', sub: what };
}

// The rooms, the agents, the outside sources and the paths to them for one status report.
// `chosen` is the session id of the agent that the person tapped, if any.
export function villageLayout(report, chosen) {
  const shown = report.runs.slice(0, ROOM_COUNT);
  const waiting = new Set(report.approvals.map((item) => item.session_id));
  const sources = [];
  const rooms = [];
  const agents = [];
  for (let slot = 0; slot < ROOM_COUNT; slot += 1) {
    const side = slot % 2 ? 'right' : 'left';
    const top = ROOM_TOPS[Math.floor(slot / 2)];
    const run = shown[slot];
    const room = { slot, side, left: side === 'left' ? 1 : 69, top, name: run ? run.name : '', busy: false };
    rooms.push(room);
    if (!run) continue;
    const reads = run.status === 'running' && run.now && run.now.outside;
    const state = run.stops ? 'stopped' : waiting.has(run.session_id) ? 'waiting' : run.status === 'running' ? 'working' : 'idle';
    const desk = { x: side === 'left' ? 18 : 82, y: top + DESK_ROW };
    let spot = desk;
    if (state === 'waiting') spot = { x: 32 + slot * 7, y: HALL_Y };
    else if (state === 'stopped') spot = { x: STREET_X, y: GATE_Y };
    else if (reads && run.now.working) {
      let at = sources.indexOf(run.now.source);
      if (at < 0 && sources.length < SOURCE_X.length) at = sources.push(run.now.source) - 1;
      if (at >= 0) spot = { x: SOURCE_X[at], y: SOURCE_Y };
    }
    room.id = run.session_id;
    room.busy = state === 'working' && spot === desk;
    agents.push({
      id: run.session_id, run, slot, state, x: spot.x, y: spot.y, desk,
      carry: state === 'stopped' ? 'stopped' : reads && !run.now.working ? 'page' : '',
      tip: tipOf(run),
    });
  }
  // The places that no agent stands at go to the sources that the shown runs read most.
  const totals = new Map();
  agents.forEach((agent) => agent.run.history.sources.forEach((source) => totals.set(source.name, (totals.get(source.name) || 0) + source.reads)));
  [...totals].sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1)).forEach(([name]) => {
    if (sources.length < SOURCE_X.length && !sources.includes(name)) sources.push(name);
  });
  // One path from each house to each shown source that its run read. A path with more reads is drawn later, on top.
  const paths = [];
  agents.forEach((agent) => agent.run.history.sources.forEach((source) => {
    const at = sources.indexOf(source.name);
    if (at < 0) return;
    const foot = { x: SOURCE_X[at], y: SOURCE_Y };
    paths.push({
      house: agent.id, slot: agent.slot, source: source.name, reads: source.reads, level: pathLevel(source.reads),
      points: [agent.desk, ...streetPath(agent.desk, foot), { x: foot.x, y: SOURCE_FOOT }],
    });
  }));
  paths.sort((a, b) => a.reads - b.reads);
  const withTip = agents.filter((agent) => agent.tip);
  const tipped = withTip.find((agent) => agent.id === chosen) || withTip.find((agent) => agent.y === SOURCE_Y);
  return {
    rooms,
    agents,
    paths,
    sources: sources.map((name, index) => ({ name, x: SOURCE_X[index] })),
    tipped: tipped ? tipped.id : null,
    working: report.runs.filter((run) => run.status === 'running').length,
    stops: report.runs.reduce((sum, run) => sum + run.stops, 0),
    notShown: report.runs.length - shown.length,
  };
}
