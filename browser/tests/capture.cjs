const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class SourceBuffer {
  constructor() { this.buffered = {length: 0}; this.updating = false; }
  appendBuffer() {}
}
class MediaSource {
  addSourceBuffer() { return new SourceBuffer(); }
  endOfStream() {}
}
class HTMLMediaElement {
  constructor() { this.currentTime = 0; this.source = ''; }
  get src() { return this.source; }
  set src(value) { this.source = value; }
}
let blobs = 0;
const URL = {createObjectURL: () => 'blob:relay-' + (++blobs)};
const store = {getState: () => ({player: {currentTrack: {id: 42}}}), dispatch() {}};
const root = {__reactFiberMock: {memoizedProps: {store}}};
let queueVersion = 0;
const context = {MediaSource, SourceBuffer, HTMLMediaElement, URL, ArrayBuffer, Uint8Array, DataView,
  btoa: value => Buffer.from(value, 'latin1').toString('base64'),
  document: {getElementById: () => root},
  window: {__zbqMods: [{getCurrentPlayqueueVersion: () => queueVersion}],
    __zbq: {setMaxFormat() {}, play() {}, pause() {}, seek() {}}}};
vm.runInNewContext(fs.readFileSync(__dirname + '/../capture.js', 'utf8'), context);
context.window.__relay.begin(42);
const previous = new MediaSource().addSourceBuffer('audio/flac');
previous.appendBuffer(new Uint8Array([99]));
assert.equal(context.window.__relay.drain().data, '');
const buffer = new MediaSource().addSourceBuffer('audio/flac');
queueVersion++;
previous.appendBuffer(new Uint8Array([98]));
const expected = [];
for (let i = 0; i < 80; i++) {
  const bytes = new Uint8Array(20000).fill(i);
  expected.push(Buffer.from(bytes)); buffer.appendBuffer(bytes); bytes.fill(255);
}
const first = context.window.__relay.drain();
const second = context.window.__relay.drain();
assert.equal(Buffer.from(first.data, 'base64').length, 1024 * 1024);
assert.equal(second.queued, 0);
assert.deepEqual(Buffer.concat([Buffer.from(first.data, 'base64'), Buffer.from(second.data, 'base64')]), Buffer.concat(expected));
const oldSource = new MediaSource();
oldSource.addSourceBuffer('audio/flac');
const activeSource = new MediaSource();
activeSource.addSourceBuffer('audio/flac');
oldSource.endOfStream();
assert.equal(context.window.__relay.drain().ended, false);
activeSource.endOfStream();
assert.equal(context.window.__relay.drain().ended, true);
console.log('Capture batching preserves small append buffers byte for byte');

{
  // The page's duration can stop short of the audio: the last segment, a few hundred bytes of
  // closing silence, comes after the buffer already reaches it. The end is the stream's own length.
  context.window.__relay.begin(42);
  queueVersion++;
  const source = new MediaSource();
  source.duration = 351;
  const tail = source.addSourceBuffer('audio/flac');
  const init = new Uint8Array(64), view = new DataView(init.buffer);
  init.set([100, 102, 76, 97], 8);
  view.setUint32(30, (44100 << 12) | (1 << 9) | (15 << 4));
  view.setUint32(34, 15512616);
  tail.appendBuffer(init);
  tail.buffered = {length: 1, end: () => 351.09};
  const before = context.window.__relay.drain();
  assert.equal(before.queued, 0);
  assert.equal(before.ended, false, 'the buffer reached the page duration, not the stream length');
  tail.appendBuffer(new Uint8Array(442).fill(7));
  tail.buffered = {length: 1, end: () => 351.76};
  const last = context.window.__relay.drain();
  assert.equal(Buffer.from(last.data, 'base64').length, 442);
  assert.equal(last.ended, true);
  console.log('A capture ends at the stream length, after the closing segment');
}

// Real boxes: an init with its timescale and default sample duration, and media
// segments placed on the timeline by their fragment's decode time.
const u32 = value => [value >>> 24 & 255, value >>> 16 & 255, value >>> 8 & 255, value & 255];
const box = (kind, ...parts) => {
  const body = parts.flatMap(part => Array.from(part));
  return Uint8Array.from([...u32(8 + body.length), ...Buffer.from(kind, 'latin1'), ...body]);
};
const FRAMES = 4 * 4608 * 3 + 1000;
function initSegment() {
  const streaminfo = new Uint8Array(34), info = new DataView(streaminfo.buffer);
  info.setUint32(10, (44100 << 12) | (1 << 9) | (15 << 4));
  info.setUint32(14, FRAMES);
  const mdhd = box('mdhd', u32(0), u32(0), u32(0), u32(44100), u32(0), u32(0));
  const trex = box('trex', u32(0), u32(1), u32(1), u32(4608), u32(0), u32(0));
  return Uint8Array.from([
    ...box('ftyp', Buffer.from('iso6')),
    ...box('moov', box('trak', box('mdia', mdhd), box('dfLa', u32(0), [0x80, 0, 0, 34], streaminfo)), box('mvex', trex))]);
}
function segment(start, samples, fill, durations) {
  const trun = durations
    ? box('trun', u32(0x301), u32(durations.length), u32(0), ...durations.map(d => [...u32(d), ...u32(8)]))
    : box('trun', u32(0x001), u32(samples), u32(0));
  const tfdt = box('tfdt', [1, 0, 0, 0], u32(Math.floor(start / 4294967296)), u32(start >>> 0));
  return Uint8Array.from([...box('styp', Buffer.from('msdh')),
    ...box('moof', box('traf', box('tfhd', u32(0), u32(1)), tfdt, trun)), ...box('mdat', new Uint8Array(64).fill(fill))]);
}
function capture(sameQueue) {
  context.window.__relay.begin(42);
  if (!sameQueue) queueVersion++;
  const source = new MediaSource();
  const sink = source.addSourceBuffer('audio/flac');
  return {source, sink};
}
function drained() {
  const parts = [];
  for (let value = context.window.__relay.drain(); ; value = context.window.__relay.drain()) {
    parts.push(Buffer.from(value.data, 'base64'));
    if (!value.queued) return {bytes: Buffer.concat(parts), value};
  }
}

{
  // A retry plays the same track again, and the official queue keeps its version:
  // the capture follows the stream's timeline instead, from decode time 0.
  const {sink} = capture(true);
  const init = initSegment(), pieces = [0, 1, 2].map(n => segment(n * 4 * 4608, 4, n));
  sink.appendBuffer(init);
  sink.appendBuffer(segment(4 * 4608, 4, 9));
  for (const piece of pieces) sink.appendBuffer(piece);
  const {bytes, value} = drained();
  assert.deepEqual(bytes, Buffer.concat([init, ...pieces]), 'the init, then the media from decode time 0');
  assert.equal(value.format.frames, FRAMES);
  assert.equal(value.ended, false, 'the last 1000 frames are still to come');
  const last = segment(3 * 4 * 4608, 0, 7, [1000]);
  sink.appendBuffer(last);
  const end = drained();
  assert.deepEqual(end.bytes, Buffer.from(last));
  assert.equal(end.value.ended, true, 'ended at the stream length, by the captured timeline');
  assert.equal(context.window.__relay.stats().skipped.start, 1);
  console.log('A retry of the same track is captured from its timeline, not the queue version');
}

{
  // The player appends again what it evicted: the copy already taken is left out.
  const {sink} = capture(false);
  const init = initSegment(), pieces = [0, 1, 2].map(n => segment(n * 4 * 4608, 4, n));
  sink.appendBuffer(init);
  sink.appendBuffer(pieces[0]); sink.appendBuffer(pieces[1]);
  sink.appendBuffer(pieces[0]); sink.appendBuffer(init);
  sink.appendBuffer(pieces[2]);
  const {bytes, value} = drained();
  assert.deepEqual(bytes, Buffer.concat([init, ...pieces]));
  assert.equal(value.error, '');
  const stats = context.window.__relay.stats();
  assert.equal(stats.skipped.repeat, 1); assert.equal(stats.skipped.init, 1);
  console.log('Media appended again is left out of the capture');
}

{
  // A gap ends the capture before the bytes after it reach a decoder.
  const {sink} = capture(false);
  const init = initSegment(), pieces = [0, 1, 2].map(n => segment(n * 4 * 4608, 4, n));
  sink.appendBuffer(init);
  sink.appendBuffer(pieces[0]);
  sink.appendBuffer(pieces[2]);
  sink.appendBuffer(pieces[1]);
  const {bytes, value} = drained();
  assert.deepEqual(bytes, Buffer.concat([init, pieces[0]]));
  assert.equal(value.error, 'Media arrived out of order');
  console.log('Media out of order ends the capture before it is handed on');
}

{
  // An init and the first media in one append are placed together.
  const {sink} = capture(false);
  const both = Uint8Array.from([...initSegment(), ...segment(0, 4, 1)]), next = segment(4 * 4608, 4, 2);
  sink.appendBuffer(both); sink.appendBuffer(next);
  const {bytes, value} = drained();
  assert.deepEqual(bytes, Buffer.concat([both, next]));
  assert.equal(value.error, '');
  console.log('An init that carries the first media starts the timeline');
}

{
  // Stopping pauses and clears even when the official seek throws, and a buffer
  // that throws on `buffered` still leaves the rest of the stats.
  const {sink} = capture(false);
  sink.appendBuffer(initSegment());
  Object.defineProperty(sink, 'buffered', {get() { throw Object.assign(new Error('gone'), {name: 'InvalidStateError'}); }});
  const stats = context.window.__relay.stats();
  assert.equal(JSON.stringify(stats.buffered), '["InvalidStateError"]');
  assert.equal(stats.captured, 1);
  const zbq = context.window.__zbq, seek = zbq.seek, pause = zbq.pause;
  let paused = false;
  zbq.seek = () => { throw new Error('no position'); };
  zbq.pause = () => { paused = true; };
  context.window.__relay.stop();
  zbq.seek = seek; zbq.pause = pause;
  assert.equal(paused, true);
  delete sink.buffered;
  assert.equal(context.window.__relay.drain().queued, 0);
  console.log('Stopping and stats survive a throwing seek and a detached buffer');
}

{
  // A page loaded again may never call play(): the element comes from where the
  // media source is attached, so the capture can still move its position.
  context.window.__relay.begin(42);
  const source = new MediaSource(), element = new HTMLMediaElement();
  element.src = context.URL.createObjectURL(source);
  element.currentTime = 12.5;
  source.addSourceBuffer('audio/flac');
  assert.equal(context.window.__relay.stats().at, 12.5);
  console.log('The media element is known from its source, without play()');
}

const stored = new Map();
context.localStorage = {setItem: (key, value) => stored.set(key, value), getItem: key => stored.get(key)};
context.window.__zbqMods = [{STORAGE_USER_KEY: 'localuser'}];
const account = {infos: {id: 42, name: 'Fixture'}, token: 'fixture-session', loading: true};
store.getState = () => ({user: account});
assert.equal(context.window.__relay.rememberSession(), true);
assert.deepEqual(JSON.parse(stored.get('localuser')), {id: 42, token: 'fixture-session', name: 'Fixture'});
store.getState = () => ({user: {id: 42}});
assert.equal(context.window.__relay.rememberSession(), false);
console.log('Browser session retention uses official storage and omits transient state');

(async () => {
  const originalMetadata = context.window.__relay.metadata;
  store.getState = () => ({user: {token: 'fixture-token'}});
  for (const status of [502, 503, 504]) {
    context.fetch = async () => ({ok: false, status});
    await assert.rejects(() => context.window.__relay.account(), new RegExp(`QobuzOutage:${status}`));
    await assert.rejects(() => originalMetadata.call(context.window.__relay, '42'), new RegExp(`QobuzOutage:${status}`));
  }
  console.log('Account and metadata fetches classify Qobuz 502/503/504 outages');

  const events = [];
  let completeMetadata;
  const metadata = new Promise(resolve => { completeMetadata = resolve; });
  const relay = context.window.__relay;
  relay.metadata = () => { events.push('metadata requested'); return metadata; };
  relay.begin = (id, quality) => { assert.equal(id, '42'); assert.equal(quality, 27); events.push('media requested'); };
  context.window.__zbq.seek = position => { assert.equal(position, 0); events.push('seek to start'); };
  let completed = false;
  const preparing = relay.prepare('42', 27).then(value => { completed = true; return value; });
  await Promise.resolve();
  assert.deepEqual(events, ['metadata requested', 'media requested', 'seek to start']);
  assert.equal(completed, false);
  const expected = {available: true, duration_ms: 180000};
  completeMetadata(expected);
  assert.equal(await preparing, expected);
  console.log('Media starts while metadata is pending; preparation still awaits metadata');
})().catch(error => { console.error(error); process.exitCode = 1; });
