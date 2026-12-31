'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function setup() {
  const handlers = {};
  const posts = [];
  const frames = [];
  let now = 100;
  const colors = new Set(['text-gray-400']);
  const arrow = {
    dataset: {dx: '1', dy: '0'}, disabled: true,
    classList: {
      toggle: (name, enabled) => enabled ? colors.add(name) : colors.delete(name),
      contains: name => colors.has(name),
    },
    addEventListener() {}, setPointerCapture() {},
  };
  const halt = {addEventListener() {}};
  const canvas = {width: 640, height: 360, getContext: () => ({drawImage() {}})};
  const status = {hidden: false, textContent: 'Connecting…'};
  const message = {textContent: ''};
  const root = {
    dataset: {csrf: 'test', frame: '/frame', move: '/move', stop: '/stop'},
    querySelectorAll: () => [arrow],
    querySelector: () => halt,
  };
  const nodes = {
    live: root, 'live-canvas': canvas, 'live-status': status,
    'live-message': message, 'live-speed': {value: '0.6'},
  };
  const document = {
    hidden: false,
    getElementById: name => nodes[name] || null,
    addEventListener: (name, handler) => { handlers[name] = handler; },
  };
  const window = {addEventListener() {}};
  const fetch = (url, options) => {
    if (url.startsWith('/frame?')) return new Promise(resolve => frames.push(resolve));
    posts.push({url, options});
    return Promise.resolve({ok: true});
  };
  const source = fs.readFileSync(path.join(__dirname, '../voyager/static/live.js'), 'utf8');
  vm.runInNewContext(source, {
    document, window, fetch, URLSearchParams,
    performance: {now: () => now},
    createImageBitmap: async () => ({width: 640, height: 360, close() {}}),
    setInterval: () => 1, clearInterval() {}, setTimeout() {},
  });
  const key = name => handlers[name]({
    key: 'ArrowRight', repeat: false, target: {tagName: 'BODY'}, preventDefault() {},
  });
  const frame = async response => {
    assert.ok(frames.length, 'the page is waiting for a frame');
    frames.shift()(response);
    await new Promise(resolve => setImmediate(resolve));
  };
  const validFrame = () => ({
    status: 200, headers: {get: name => name === 'X-Frame-Sequence' ? '1' : null},
    blob: async () => ({}),
  });
  return {arrow, document, key, posts, frame, status, validFrame, setNow: value => { now = value; }};
}

test('movement is unavailable before the first frame and restored after a frame', async () => {
  const ui = setup();
  ui.key('keydown');
  assert.equal(ui.arrow.disabled, true);
  assert.deepEqual(ui.posts, []);
  await ui.frame(ui.validFrame());
  assert.equal(ui.arrow.disabled, false);
  assert.equal(ui.arrow.classList.contains('text-gray-100'), true);
  assert.equal(ui.arrow.classList.contains('text-gray-400'), false);
  ui.key('keydown');
  ui.key('keyup');
  assert.deepEqual(ui.posts.map(post => post.url), ['/move', '/stop']);
});

test('losing video disables controls and stops an ongoing movement', async () => {
  const ui = setup();
  await ui.frame(ui.validFrame());
  ui.key('keydown');
  await ui.frame({status: 503, headers: {get: () => null}, json: async () => ({error: 'Offline'})});
  assert.equal(ui.arrow.disabled, true);
  assert.equal(ui.arrow.classList.contains('text-gray-400'), true);
  assert.deepEqual(ui.posts.map(post => post.url), ['/move', '/stop']);
  ui.key('keydown');
  assert.equal(ui.posts.length, 2);
});

test('a stale stream disables controls even when the server returns no new frame', async () => {
  const ui = setup();
  await ui.frame(ui.validFrame());
  ui.setNow(5101);
  await ui.frame({status: 204, headers: {get: () => null}});
  assert.equal(ui.arrow.disabled, true);
  assert.equal(ui.status.textContent, 'Connecting…');
  ui.key('keydown');
  assert.deepEqual(ui.posts, []);
});
