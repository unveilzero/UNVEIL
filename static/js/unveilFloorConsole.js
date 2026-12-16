// UNVEIL Floor: the wording of a console line, of a run history and of a wait time.
// These functions touch no page element, so a test can run them without a browser.

const MAX_COMMAND_CHARS = 300;

// A text cut to a length, with a mark that shows the cut.
export function clip(text, max) {
  return text.length > max ? text.slice(0, max) + ' …' : text;
}

// The words for one tool call: the tool and its command, cut to a length.
function toolText(call) {
  const shown = clip(String(call.command || ''), MAX_COMMAND_CHARS);
  return shown ? call.tool + ': ' + shown : String(call.tool);
}

// One event of an agent run stream as a console line, or null for an event the console does not show.
export function consoleLine(event) {
  if (!event || typeof event !== 'object') return null;
  if (event.type === 'agent_step') return { kind: 'round', text: 'Round ' + event.round };
  if (event.type !== 'tool_start' && event.type !== 'tool_output') return null;
  if (event.type === 'tool_start') return { kind: 'tool', text: toolText(event) };
  const failed = typeof event.exit_code === 'number' && event.exit_code !== 0;
  return { kind: failed ? 'failed' : 'done', text: toolText(event) };
}

// The level of the path from a house to a source. A path grows with each read: [first read count, level name].
const PATH_LEVELS = [[40, 'main road'], [15, 'road'], [5, 'path'], [1, 'trail']];

export function pathLevel(reads) {
  return PATH_LEVELS.find(([from]) => reads >= from)[1];
}

// The history of one run as console lines: its counts, its sources with the level of each path, and its newest tool calls.
export function historyLines(run) {
  const { calls, newest, sources, sources_total: total } = run.history;
  const lines = [{ kind: 'round', text: 'Tool calls in this run: ' + calls + ' · Outside sources: ' + total }];
  sources.forEach((source) => lines.push({ kind: 'source', text: source.name + ' · ' + pathLevel(source.reads) + ' · reads: ' + source.reads }));
  if (total > sources.length) lines.push({ kind: 'round', text: 'Sources not in this list: ' + (total - sources.length) });
  if (newest.length) lines.push({ kind: 'round', text: 'Newest tool calls:' });
  newest.forEach((call) => lines.push({ kind: 'tool', text: toolText(call) }));
  lines.push({ kind: 'round', text: 'The counts are for this run, while UNVEIL holds the run in memory.' });
  return lines;
}

// The time until an approval expires, as words.
export function timeLeft(seconds) {
  if (seconds <= 0) return 'expired';
  if (seconds < 60) return 'expires in ' + Math.ceil(seconds) + ' s';
  return 'expires in ' + Math.ceil(seconds / 60) + ' min';
}
