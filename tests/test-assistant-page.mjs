import assert from 'node:assert/strict'
import { test } from 'node:test'
import { connectXo, xoBridge } from '../SOURCES/assistant-ui/app.mjs'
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
