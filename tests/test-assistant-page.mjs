import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createRequire } from 'node:module'
import { connectXo, modelHint, renderModels, xoBridge } from '../SOURCES/assistant-ui/app.mjs'
import { messages } from '../SOURCES/assistant-ui/locales.mjs'

// Fake XO WebSocket: answers each JSON-RPC call through a handler and records it.
function fakeSocket(handler) {
  const sent = []
  class Socket {
    constructor(url) {
      this.url = url; this.listeners = {}
      Socket.last = this
      setImmediate(() => this.emit('open', {}))
    }
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn) }
    emit(type, event) { for (const fn of this.listeners[type] ?? []) fn(event) }
    send(data) {
      const message = JSON.parse(data); sent.push(message)
      const reply = handler(message)
      // A broadcast without id first, as XO sends object updates on the same socket.
      setImmediate(() => {
        this.emit('message', { data: JSON.stringify({ jsonrpc: '2.0', method: 'all', params: {} }) })
        this.emit('message', { data: JSON.stringify({ jsonrpc: '2.0', id: message.id, ...reply }) })
      })
    }
    close() { this.emit('close', {}) }
  }
  return { Socket, sent }
}
const here = { protocol: 'https:', host: 'xoa.test' }

test('signs in with the XO session cookie before any assistant call', async () => {
  const { Socket, sent } = fakeSocket(m => ({ result: m.method === 'session.signIn' ? { id: 'admin' } : { installed: true } }))
  const xo = connectXo({ WebSocketImpl: Socket, location: here, cookie: () => 'lang=fr; token=abc%3D; other=1' })
  assert.deepEqual(await xo.call('xoaAssistant.getState'), { installed: true })
  assert.equal(Socket.last.url, 'wss://xoa.test/api/')
  assert.deepEqual(sent.map(m => [m.method, m.params]), [['session.signIn', { token: 'abc=' }], ['xoaAssistant.getState', {}]])
})

test('no session cookie means no call is sent', async () => {
  const { Socket, sent } = fakeSocket(() => ({ result: null }))
  const xo = connectXo({ WebSocketImpl: Socket, location: here, cookie: () => 'lang=en' })
  await assert.rejects(xo.call('xoaAssistant.getState'), /signed_out/)
  assert.equal(sent.length, 0)
})

test('server errors reject the call, and a closed socket rejects pending calls', async () => {
  const { Socket } = fakeSocket(m => m.method === 'session.signIn' ? { result: {} } : { error: { code: 10, message: 'assistant_unavailable' } })
  const xo = connectXo({ WebSocketImpl: Socket, location: here, cookie: () => 'token=t' })
  await assert.rejects(xo.call('xoaAssistant.send', { text: 'x' }), /assistant_unavailable/)
  const silent = fakeSocket(m => m.method === 'session.signIn' ? { result: {} } : undefined)
  silent.Socket.prototype.send = function (data) {
    const message = JSON.parse(data)
    if (message.method === 'session.signIn') setImmediate(() => this.emit('message', { data: JSON.stringify({ jsonrpc: '2.0', id: message.id, result: {} }) }))
  }
  const pending = connectXo({ WebSocketImpl: silent.Socket, location: here, cookie: () => 'token=t' })
  const call = pending.call('xoaAssistant.send', { text: 'x' })
  await new Promise(resolve => setTimeout(resolve, 5))
  pending.close()
  await assert.rejects(call, /connection_closed/)
})

test('a send reply becomes text, localized rejection, proposal and done events', async () => {
  const calls = []
  const proposal = { id: 'p', status: 'pending' }
  const xo = { call: async (method, params) => { calls.push([method, params]); return { text: 'Voici', rejected: 'name_collision', proposal } } }
  const events = []
  await xoBridge(xo, 'fr').send({ text: 'une VM', locale: 'fr' }, { signal: new AbortController().signal, onEvent: e => events.push(e) })
  assert.deepEqual(calls, [['xoaAssistant.send', { text: 'une VM', locale: 'fr' }]])
  assert.deepEqual(events.map(e => e.type), ['text', 'text', 'proposal', 'done'])
  assert.ok(events[1].text.includes(messages.fr.reasons.name_collision))
})

test('cancel and decide send only the opaque id and decision', async () => {
  const calls = []
  const bridge = xoBridge({ call: async (method, params) => { calls.push([method, params]); return {} } }, 'en')
  await bridge.cancel(); await bridge.decide({ id: 'p', decision: 'approve', spec: { evil: true } })
  assert.deepEqual(calls, [['xoaAssistant.cancel', undefined], ['xoaAssistant.decideProposal', { id: 'p', decision: 'approve' }]])
})

test('every locale has the page and rejection strings', () => {
  for (const lang of ['en', 'fr', 'ja', 'de', 'es']) {
    for (const key of ['pageTitle', 'switchOn', 'switchOff', 'offNotice', 'notInstalled', 'liveNotice', 'created', 'rejectedReason']) assert.ok(messages[lang][key], lang + key)
    assert.deepEqual(Object.keys(messages[lang].reasons).sort(), Object.keys(messages.en.reasons).sort())
  }
})

test('the model status is re-read after every reply, even a failed one', async () => {
  let turns = 0
  const ok = xoBridge({ call: async () => ({ text: 'ok' }) }, 'en', () => turns++)
  await ok.send({ text: 'a VM' }, { signal: new AbortController().signal, onEvent: () => {} })
  const failing = xoBridge({ call: async () => { throw new Error('assistant_unavailable') } }, 'en', () => turns++)
  await assert.rejects(failing.send({ text: 'a VM' }, { signal: new AbortController().signal, onEvent: () => {} }))
  assert.equal(turns, 2)
})

test('the hint says what to expect for each model state', () => {
  const t = messages.en
  assert.equal(modelHint(null, t), '')
  assert.equal(modelHint({ slm: 'ready', laya: 'ready' }, t), '')
  assert.equal(modelHint({ slm: 'down', laya: 'ready' }, t), t.modelHints.noSlm)
  assert.equal(modelHint({ slm: 'starting', laya: 'ready' }, t), t.modelHints.noSlm)
  assert.equal(modelHint({ slm: 'off', laya: 'ready' }, t), t.modelHints.noSlm)
  assert.equal(modelHint({ slm: 'ready', laya: 'down' }, t), t.modelHints.noLaya)
  assert.equal(modelHint({ slm: 'off', laya: 'down' }, t), t.modelHints.none)
})

for (const lang of ['en', 'fr', 'ja', 'de', 'es']) test(`model status icons and words in ${lang}`, () => {
  const { parseHTML } = createRequire(import.meta.url)(process.env.ASSISTANT_DOM_MODULE ?? 'linkedom')
  const { document } = parseHTML('<html><body></body></html>')
  const t = messages[lang]
  const list = document.createElement('ul'), hint = document.createElement('p')
  renderModels({ document, list, hint, models: { slm: 'down', laya: 'ready' }, text: t })
  const items = [...list.querySelectorAll('li')]
  assert.equal(items.length, 2)
  assert.equal(items[0].textContent, t.modelLine.replace('{model}', t.models.slm).replace('{state}', t.modelStates.down))
  assert.equal(items[1].textContent, t.modelLine.replace('{model}', t.models.laya).replace('{state}', t.modelStates.ready))
  assert.ok(items[0].querySelector('i').className.includes('text-danger')); assert.ok(items[1].querySelector('i').className.includes('text-success'))
  assert.equal(items[0].title, t.modelRoles.slm)
  assert.equal(hint.textContent, t.modelHints.noSlm); assert.equal(hint.hidden, false); assert.ok(hint.className.includes('alert-warning'))
  renderModels({ document, list, hint, models: { slm: 'off', laya: 'off' }, text: t })
  assert.ok(hint.className.includes('alert-info')); assert.equal(hint.textContent, t.modelHints.none)
  assert.ok(list.querySelector('i').className.includes('fa-circle-o'))
  renderModels({ document, list, hint, models: { slm: 'ready', laya: 'ready' }, text: t })
  assert.equal(hint.hidden, true)
  renderModels({ document, list, hint, models: null, text: t })
  assert.equal(list.hidden, true); assert.equal(list.children.length, 0)
  for (const key of ['ready', 'starting', 'down', 'off']) assert.ok(t.modelStates[key], lang + key)
  for (const key of ['noSlm', 'noLaya', 'none']) assert.ok(t.modelHints[key], lang + key)
})
