// UNVEIL Floor: the wording of a console line and of a wait time.
// These functions touch no page element, so a test can run them without a browser.

const MAX_COMMAND_CHARS = 300;

// One event of an agent run stream as a console line, or null for an event the console does not show.
export function consoleLine(event) {
  if (!event || typeof event !== 'object') return null;
  if (event.type === 'agent_step') return { kind: 'round', text: 'Round ' + event.round };
  if (event.type !== 'tool_start' && event.type !== 'tool_output') return null;
  const command = String(event.command || '');
  const shown = command.length > MAX_COMMAND_CHARS ? command.slice(0, MAX_COMMAND_CHARS) + ' …' : command;
  const text = shown ? event.tool + ': ' + shown : String(event.tool);
  if (event.type === 'tool_start') return { kind: 'tool', text };
  const failed = typeof event.exit_code === 'number' && event.exit_code !== 0;
  return { kind: failed ? 'failed' : 'done', text };
}

// The time until an approval expires, as words.
export function timeLeft(seconds) {
  if (seconds <= 0) return 'expired';
  if (seconds < 60) return 'expires in ' + Math.ceil(seconds) + ' s';
  return 'expires in ' + Math.ceil(seconds / 60) + ' min';
}
