import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const source = await readFile(new URL('../../services/chat/app/static/sync.js', import.meta.url), 'utf8');
const { Timeline } = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
const message = seq => ({ message_id: `id-${seq}`, seq, text: `message ${seq}` });
const page = (first, last) => ({ items: Array.from({ length: Math.max(0, last-first+1) }, (_, i) => message(i+first)), has_more: first>1 });

test('ready catch-up fills more than two pages and deduplicates live events', async () => {
  const t = new Timeline();
  t.initialize(page(1, 10));
  t.ingest(message(260));
  const requested = [];
  await t.syncTo(260, async after => { requested.push(after); return page(after+1, Math.min(after+100,260)); });
  assert.deepEqual(requested,[10,110,210]);
  assert.equal(t.cursor,260);
  assert.equal(t.ordered().length,260);
  t.ingest(message(260));
  assert.equal(t.ordered().length,260);
});

test('an event received before history cannot move the initial snapshot past a gap', async () => {
  const t = new Timeline();
  t.ingest(message(53));
  t.initialize(page(31,50));
  assert.equal(t.cursor,50);
  await t.syncTo(53, async () => page(51,53));
  assert.equal(t.cursor,53);
  t.older(page(11,30));
  assert.equal(t.cursor,53);
  assert.equal(t.oldest,11);
});

test('concurrent sync raises target without starting a competing history request', async () => {
  const t = new Timeline();
  t.initialize(page(1,1));
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  const calls=[];
  const fetch = async after => { calls.push(after); if (after===1) await waiting; return page(after+1, after+1); };
  const first = t.syncTo(2,fetch);
  const second = t.syncTo(4,fetch);
  release();
  await Promise.all([first,second]);
  assert.deepEqual(calls,[1,2,3]);
  assert.equal(t.cursor,4);
});

test('history failure retains continuous cursor and retry recovers', async () => {
  const t = new Timeline();
  t.initialize(page(1,1));
  t.ingest(message(4));
  await assert.rejects(t.syncTo(4, async () => page(3,4)));
  assert.equal(t.cursor,1);
  await t.syncTo(4, async () => page(2,4));
  assert.equal(t.cursor,4);
});

test('empty dialogs, reordered duplicates and conflicting sequences', () => {
  const t = new Timeline();
  t.initialize(page(1,0));
  t.ingest(message(2));
  assert.equal(t.cursor,0);
  t.ingest(message(1));
  assert.equal(t.cursor,2);
  t.ingest(message(1));
  assert.equal(t.messages.size,2);
  assert.throws(() => t.ingest({ ...message(1), message_id:'different' }));
  assert.throws(() => t.ingest({ ...message(1), seq:3 }));
  assert.throws(() => t.ingest(message(0)));
});
