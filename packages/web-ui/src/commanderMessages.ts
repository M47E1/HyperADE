import type { StreamMessage } from './state';
import type { Message } from './types';

function overlap(snapshot: string, replay: string) {
  if (snapshot.includes(replay)) return replay.length;
  // Find the longest overlapping suffix in linear time, even for repeated text.
  const count = Math.min(snapshot.length, replay.length);
  const prefix = new Uint32Array(count);
  for (let i = 1, j = 0; i < count; i++) {
    while (j && replay[i] !== replay[j]) j = prefix[j - 1];
    prefix[i] = replay[i] === replay[j] ? ++j : j;
  }
  let matched = 0;
  for (let i = snapshot.length - count; i < snapshot.length; i++) {
    while (matched && snapshot[i] !== replay[matched]) matched = prefix[matched - 1];
    if (snapshot[i] === replay[matched]) matched++;
  }
  return matched;
}

export function visibleMessages(history: Message[] | undefined, prompt: string | undefined, messages: StreamMessage[]) {
  if (!prompt && !messages.length) return history ?? [];
  const rows = [...(history ?? [])];
  let lastUser = rows.length - 1;
  while (lastUser >= 0 && rows[lastUser].role !== 'user') lastUser--;
  const needsPrompt = Boolean(prompt && prompt !== rows[lastUser]?.text);
  if (needsPrompt && prompt) rows.push({ role: 'user', text: prompt });
  let from = needsPrompt ? rows.length : lastUser + 1;
  for (const { id, text, replay } of messages) {
    const index = rows.findIndex((row, i) => i >= from && row.role === 'assistant' && (row.id === id ||
      (row.text && (replay ? !row.id && overlap(row.text, replay) > 0 :
        row.text.startsWith(text) || text.startsWith(row.text)))));
    if (index < 0) { rows.push({ id, role: 'assistant', text: (replay ?? '') + text }); from = rows.length; }
    else {
      const snapshot = rows[index].text;
      const merged = replay ? snapshot + replay.slice(overlap(snapshot, replay)) + text :
        text.length > snapshot.length ? text : snapshot;
      if (merged !== snapshot) rows[index] = { ...rows[index], text: merged };
      from = index + 1;
    }
  }
  return rows;
}
