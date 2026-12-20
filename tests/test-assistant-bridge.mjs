import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { createServer } from 'node:http'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import { createBridge, probeModel, state } from '../SOURCES/xoa-hl-xo-bridge.mjs'

function fixture(options = {}) {
  const events = [], commands = []
  let turn = 0, allowed = true, enabled = true
  const connection = new EventEmitter(); connection.user = 'alice'
  connection.get = () => connection.user
  const xo = { apiContext: { user: { id: 'alice', permission: 'admin' }, permission: 'admin', connection },
    getUser: async () => ({ permission: allowed ? 'admin' : 'read' }) }
  const command = async message => {
    commands.push(message); events.push(message.action)
    if (message.action === 'begin') return { turn_id: 'turn-' + ++turn }
    if (message.action === 'get') {
      if (message.id === 'foreign') throw new Error('private error')
      return { id: message.id, status: 'pending', mode: 'propose_only' }
    }
    if (message.action === 'decide') return { id: message.id, status: 'approved_dry_run', created: false }
    return { revoked: true }
  }
  const bridge = createBridge({ isEnabled: async () => enabled, command,
    inventory: async () => { events.push('inventory'); return { fresh: true } }, ...options })
  return { xo, bridge, command, commands, events, connection, disable: () => { enabled = false },
    demote: () => { allowed = false } }
}
test('disabled or unauthenticated callers never start a command', async () => {
  for (const change of [f => f.disable(), f => { f.xo.apiContext = undefined },
    f => { f.xo.apiContext.permission = 'read' }, f => { f.connection.user = undefined }]) {
    const f = fixture(); change(f)
    await assert.rejects(async () => f.bridge.conversation(f.xo), /assistant_unavailable/)
    assert.equal(f.commands.length, 0)
  }
})
test('simultaneous acquisition shares one bounded authenticated conversation', async () => {
  const f = fixture({ maxSessions: 1 })
  const [a, b] = await Promise.all([f.bridge.conversation(f.xo), f.bridge.conversation(f.xo)])
  assert.equal(a, b)
  const context = await a.begin('日本語のリクエスト')
  assert.equal(context.owner, 'alice'); assert.equal(context.request, '日本語のリクエスト')
  assert.match(context.session, /^[a-f0-9]{64}$/); assert.equal(Object.isFrozen(context), true)
  assert.equal(f.commands[0].session, context.session)
})
test('approval resolves ownership first and uses fresh server inventory', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo)
  await c.begin('a VM')
  const result = await c.decide('proposal', 'approve')
  assert.equal(result.created, false)
  assert.deepEqual(f.events, ['begin', 'get', 'inventory', 'decide'])
  assert.deepEqual(f.commands.at(-1).snapshot, { fresh: true })
  assert.equal(f.commands.at(-1).owner, 'alice')
})
test('a third simultaneous inventory read waits for a free slot instead of failing', async () => {
  let reading = 0, most = 0
  const inventory = async () => { most = Math.max(most, ++reading); await new Promise(r => setTimeout(r, 150)); reading--; return { fresh: true } }
  const f = fixture({ inventory, maxSessions: 3 })
  const users = ['alice', 'bob', 'carol'].map(id => {
    const connection = new EventEmitter(); connection.user = id; connection.get = () => connection.user
    return { apiContext: { user: { id, permission: 'admin' }, permission: 'admin', connection }, getUser: async () => ({ permission: 'admin' }) }
  })
  const results = await Promise.all(users.map(async xo => (await f.bridge.conversation(xo)).decide('proposal', 'approve')))
  assert.deepEqual(results.map(r => r.created), [false, false, false])
  assert.equal(most, 2)
})
test('foreign proposal and invalid decisions cannot trigger inventory/approval', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo)
  await assert.rejects(c.decide('foreign', 'approve'))
  await assert.rejects(c.decide('proposal', 'yes'), /assistant_unavailable/)
  assert.deepEqual(f.events, ['get'])
})
test('rejection uses no inventory', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo)
  await c.decide('proposal', 'reject')
  assert.deepEqual(f.events, ['get', 'decide'])
  assert.equal(f.commands.at(-1).snapshot, null)
})
test('cancellation durably revokes before stopping worker and acknowledging', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo)
  const context = await c.begin('a VM')
  c.attachWorker(context.turn_id, async () => f.events.push('stop'))
  assert.deepEqual(await c.cancel(), { cancelled: true })
  f.events.push('ack')
  assert.deepEqual(f.events, ['begin', 'revoke', 'stop', 'ack'])
  assert.throws(() => c.attachWorker(context.turn_id, async () => {}), /assistant_unavailable/)
})
test('failed worker cleanup keeps cancellation blocked and retryable', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo), context = await c.begin('a VM')
  let attempts = 0
  c.attachWorker(context.turn_id, async () => { if (++attempts === 1) throw new Error('still running') })
  await assert.rejects(c.cancel(), /still running/)
  await c.cancel()
  assert.equal(attempts, 2); assert.equal(f.events.filter(e => e === 'revoke').length, 1)
})
test('failed durable revocation cannot stop worker or acknowledge cancellation', async () => {
  let failing = true
  const f = fixture({ command: async message => {
    if (message.action === 'begin') return { turn_id: 'turn' }
    if (failing) throw new Error('database unavailable')
    return { revoked: true }
  } })
  const c = await f.bridge.conversation(f.xo), context = await c.begin('a VM')
  let stopped = false
  c.attachWorker(context.turn_id, async () => { stopped = true })
  await assert.rejects(c.cancel()); assert.equal(stopped, false)
  failing = false; await c.cancel(); assert.equal(stopped, true)
})
test('decisions stay blocked while worker runs; stale completion cannot detach replacement', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo), first = await c.begin('first')
  c.attachWorker(first.turn_id, async () => {})
  await assert.rejects(c.decide('proposal', 'approve'), /assistant_unavailable/)
  const second = await c.begin('second')
  c.attachWorker(second.turn_id, async () => {})
  c.workerFinished(first.turn_id)
  await assert.rejects(c.decide('proposal', 'approve'), /assistant_unavailable/)
  c.workerFinished(second.turn_id)
  await c.decide('proposal', 'approve')
})
test('logout during turn startup revokes its durable turn', async () => {
  const f = fixture({ command: async message => {
    f.events.push(message.action)
    if (message.action === 'begin') { f.connection.user = undefined; return { turn_id: 'turn' } }
    return { revoked: true }
  } })
  const c = await f.bridge.conversation(f.xo)
  await assert.rejects(c.begin('a VM'), /assistant_unavailable/)
  assert.deepEqual(f.events, ['begin', 'revoke'])
})
test('role revocation while inventory is read prevents committing the decision', async () => {
  const f = fixture({ inventory: async () => { f.demote(); return { fresh: true } } })
  const c = await f.bridge.conversation(f.xo)
  await assert.rejects(c.decide('proposal', 'approve'), /assistant_unavailable/)
  assert.deepEqual(f.events, ['get'])
})
test('disable revokes pending turn and closes authenticated conversation', async () => {
  const f = fixture(), c = await f.bridge.conversation(f.xo), context = await c.begin('a VM')
  c.attachWorker(context.turn_id, async () => f.events.push('stop'))
  f.disable()
  await assert.rejects(f.bridge.conversation(f.xo), /assistant_unavailable/)
  assert.equal(c.closed, true)
  assert.equal(f.commands.at(-1).reason, 'disabled')
  assert.deepEqual(f.events, ['begin', 'revoke', 'stop'])
})
test('connection close cleans up only its own identity and releases capacity', async () => {
  const f = fixture({ maxSessions: 1 }), c = await f.bridge.conversation(f.xo)
  await c.begin('a VM'); f.connection.emit('close')
  await c.close()
  assert.equal(c.closed, true)
  assert.equal(f.commands.at(-1).reason, 'disconnected')
  await assert.rejects(f.bridge.conversation(f.xo), /assistant_unavailable/)
  const next = fixture()
  assert.notEqual(await f.bridge.conversation(next.xo), c)
})
test('disconnect during asynchronous acquisition never creates a conversation', async () => {
  let configured
  const f = fixture({ isEnabled: () => new Promise(resolve => { configured = resolve }) })
  const pending = f.bridge.conversation(f.xo)
  await new Promise(resolve => setImmediate(resolve))
  f.connection.emit('close'); configured(true)
  await assert.rejects(pending, /assistant_unavailable/)
  assert.equal(f.commands.length, 0)
})
test('published API patch exposes only authenticated assistant methods', async () => {
  const patch = await readFile(new URL('../patches/300-xoa-hl-assistant-api.patch', import.meta.url), 'utf8')
  const source = patch.split('\n').filter(line => line.startsWith('+') && !line.startsWith('+++')).map(line => line.slice(1)).join('\n')
  const api = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))
  assert.deepEqual(Object.keys(api).sort(), ['cancel', 'decideProposal', 'getProposal', 'getState', 'send', 'setEnabled'])
  for (const name of ['cancel', 'decideProposal', 'getProposal', 'send', 'setEnabled']) assert.equal(api[name].permission, 'admin')
  assert.deepEqual(Object.keys(api.decideProposal.params).sort(), ['decision', 'id'])
  assert.deepEqual(Object.keys(api.send.params).sort(), ['locale', 'text'])
  assert.deepEqual(api.setEnabled.params, { enabled: { type: 'boolean' } })
  const absent = { installed: false, enabled: false, chat_available: false, live_execution_available: false }
  assert.deepEqual(await api.getState.call({ apiContext: { permission: 'read' } }), absent)
  assert.deepEqual(await api.getState.call({ apiContext: { permission: 'admin' } }), absent)
  await assert.rejects(api.decideProposal.call({}, { id: 'test', decision: 'approve' }), /assistant_unavailable/)
  await assert.rejects(api.send.call({}, { text: 'a VM' }), /assistant_unavailable/)
})

const GIB = 1024 ** 3
const snapshotV3 = { version: 3, data: { templates: [{ id: 'tpl-id', disks: [{ userdevice: '0', size_bytes: 10 * GIB, sr_id: 'sr-id' }] }] } }
const spec = { name: 'build-01', template: 'alma', vcpus: 2, memory_mb: 2048, disk_gb: 20, sr: 'local', network: 'LAN', tags: ['xoa-hl-assistant'] }
function liveFixture({ live = true, engineResult, createVm } = {}) {
  const config = { enabled: true, engine: 'laya', live_creation: live, laya: { url: 'http://127.0.0.1:8765' } }
  const seen = { engine: [], created: [] }
  const f = fixture()
  const base = f.command
  f.bridge = createBridge({ isEnabled: async () => true, readConfig: async () => config, inventory: async () => snapshotV3,
    engine: async (message, signal) => { seen.engine.push(message); return engineResult ? engineResult(message, signal) : { kind: 'proposal', text: 'Here', spec } },
    createVm: createVm ?? (async (xo, connection, params) => { seen.created.push({ connection, params }); return 'vm-xo-id' }),
    command: async message => {
      if (message.action === 'propose') { f.commands.push(message); return { proposal: { id: 'p1', status: 'pending', mode: message.live ? 'live' : 'propose_only', spec: message.spec } } }
      if (message.action === 'get') { f.commands.push(message); return { id: message.id, status: 'pending', mode: live ? 'live' : 'propose_only' } }
      if (message.action === 'decide') {
        f.commands.push(message)
        return { id: message.id, status: 'executing', execution: { spec, resource_ids: { host: 'h-id', template: 'tpl-id', sr: 'sr-id', network: 'net-id' } } }
      }
      if (message.action === 'complete') { f.commands.push(message); return { id: message.id, status: message.vm_id ? 'created' : 'failed', vm_id: message.vm_id ?? undefined } }
      return base(message)
    } })
  return { ...f, seen, config }
}

test('a chat turn reads fresh inventory, runs the engine and stores a validated proposal', async () => {
  const f = liveFixture(), c = await f.bridge.conversation(f.xo)
  const reply = await c.send('I need a build VM', 'fr')
  assert.equal(reply.text, 'Here'); assert.equal(reply.proposal.id, 'p1'); assert.equal(reply.proposal.mode, 'live')
  assert.equal(f.seen.engine[0].locale, 'fr'); assert.deepEqual(f.seen.engine[0].inventory, snapshotV3)
  assert.equal(f.seen.engine[0].previous, null)
  assert.deepEqual(f.commands.map(m => m.action), ['begin', 'propose'])
  await c.send('yes but 4 GB', 'xx')
  assert.deepEqual(f.seen.engine[1].previous, spec); assert.equal(f.seen.engine[1].locale, 'en')
})
test('store rejection is reported, not proposed', async () => {
  const f = liveFixture()
  const rejecting = createBridge({ isEnabled: async () => true, readConfig: async () => f.config, inventory: async () => snapshotV3,
    engine: async () => ({ kind: 'proposal', text: 't', spec }),
    command: async m => m.action === 'begin' ? { turn_id: 'turn-1' } : m.action === 'propose' ? { rejected: 'name_collision' } : { revoked: true } })
  const reply = await (await rejecting.conversation(f.xo)).send('x', 'en')
  assert.equal(reply.proposal, null); assert.equal(reply.rejected, 'name_collision')
})
test('Stop aborts a running engine and revokes the turn', async () => {
  let started
  const ready = new Promise(resolve => { started = resolve })
  const f = liveFixture({ engineResult: (message, signal) => new Promise((resolve, reject) => {
    started(); signal.addEventListener('abort', () => reject(new Error('killed')))
  }) })
  const c = await f.bridge.conversation(f.xo)
  const turn = c.send('slow', 'en')
  await ready
  const cancelled = c.cancel()
  await assert.rejects(turn)
  assert.deepEqual(await cancelled, { cancelled: true })
  // The engine runs before a turn begins, so a first-request Stop has no turn to revoke.
  assert.deepEqual(f.commands.map(m => m.action), [])
})
test('Stop during a later request revokes the waiting plan', async () => {
  let slow = false
  const f = liveFixture({ engineResult: (message, signal) => !slow ? { kind: 'proposal', text: 'Here', spec }
    : new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(new Error('killed')))) })
  const c = await f.bridge.conversation(f.xo)
  await c.send('a build VM', 'en'); slow = true
  const turn = c.send('bigger', 'en')
  await new Promise(resolve => setImmediate(resolve))
  await c.cancel(); await assert.rejects(turn)
  assert.deepEqual(f.commands.map(m => m.action), ['begin', 'propose', 'revoke'])
})
test('a chat confirmation builds the waiting plan like the Build button', async () => {
  const f = liveFixture({ engineResult: message => message.proposal_pending ? { kind: 'confirm', text: 'Building' } : { kind: 'proposal', text: 'Here', spec } })
  const c = await f.bridge.conversation(f.xo)
  await c.send('a build VM', 'en')
  const reply = await c.send('ok, go ahead', 'en')
  assert.equal(reply.text, 'Building'); assert.equal(reply.proposal.status, 'created'); assert.equal(reply.proposal.vm_id, 'vm-xo-id')
  assert.equal(f.seen.created.length, 1)
  assert.deepEqual(f.commands.map(m => m.action), ['begin', 'propose', 'get', 'decide', 'complete'])
  // Nothing waits any more: a second 'ok' cannot build again.
  await c.send('ok', 'en')
  assert.equal(f.seen.engine.at(-1).proposal_pending, false); assert.equal(f.seen.created.length, 1)
})
test('a confirmation never builds when live creation was switched off after proposing', async () => {
  const f = liveFixture({ engineResult: message => message.proposal_pending ? { kind: 'confirm', text: 'Building' } : { kind: 'proposal', text: 'Here', spec } })
  const c = await f.bridge.conversation(f.xo)
  await c.send('a build VM', 'en'); f.config.live_creation = false
  const reply = await c.send('ok', 'en')
  assert.equal(f.seen.created.length, 0); assert.equal(reply.proposal, null); assert.equal(reply.rejected, 'proposal_unavailable')
})
test('an answer to a template question carries the original request', async () => {
  const f = liveFixture({ engineResult: message => message.pending ? { kind: 'proposal', text: 'Here', spec }
    : { kind: 'clarify', text: 'Which one?', options: ['alpine-3-20-mini', 'almalinux-9-build'] } })
  const c = await f.bridge.conversation(f.xo)
  await c.send('create a small linux VM', 'en')
  await c.send('alpine mini', 'en')
  assert.deepEqual(f.seen.engine[1].pending, { request: 'create a small linux VM', options: ['alpine-3-20-mini', 'almalinux-9-build'] })
  // The store requires the proposal request to equal the turn request.
  assert.equal(f.commands.find(m => m.action === 'propose').request, 'create a small linux VM\nalpine mini')
  assert.equal(f.commands.filter(m => m.action === 'begin').at(-1).request, 'create a small linux VM\nalpine mini')
  await c.send('another one', 'en')
  assert.equal(f.seen.engine[2].pending, null)
})
test('after a plan with a guessed OS, the next turn gets its request and a swap is audited whole', async () => {
  const f = liveFixture({ engineResult: message => message.request === 'I need a web server'
    ? { kind: 'proposal', text: 'Here', spec, decisions: { os_guess: 'debian-13-cloud' } }
    : message.previous_request ? { kind: 'proposal', text: 'Here', spec, decisions: { os_swap: true } }
      : { kind: 'proposal', text: 'Here', spec } })
  const c = await f.bridge.conversation(f.xo)
  await c.send('I need a web server', 'en')
  await c.send('AlmaLinux instead', 'en')
  await c.send('Debian instead', 'en')
  assert.deepEqual(f.seen.engine.map(m => m.previous_request), [null, 'I need a web server', null])
  assert.equal(f.commands.filter(m => m.action === 'propose')[1].request, 'I need a web server\nAlmaLinux instead')
})
test('live creation is the default when the setting is absent', async () => {
  const f = liveFixture(); delete f.config.live_creation
  const reply = await (await f.bridge.conversation(f.xo)).send('a build VM', 'en')
  assert.equal(reply.proposal.mode, 'live')
})
test('live approval calls vm.create once on the approver connection and records the VM', async () => {
  const f = liveFixture(), c = await f.bridge.conversation(f.xo)
  const result = await c.decide('p1', 'approve')
  assert.deepEqual(result, { id: 'p1', status: 'created', vm_id: 'vm-xo-id' })
  assert.equal(f.seen.created.length, 1); assert.equal(f.seen.created[0].connection, f.connection)
  const { params } = f.seen.created[0]
  assert.equal(params.template, 'tpl-id'); assert.equal(params.bootAfterCreate, false)
  assert.deepEqual(params.VIFs, [{ network: 'net-id' }]); assert.equal(params.affinityHost, 'h-id')
  assert.deepEqual(params.existingDisks, { 0: { $SR: 'sr-id', size: 20 * GIB } })
  assert.deepEqual(f.commands.map(m => m.action), ['get', 'decide', 'complete'])
  assert.equal('execution' in result, false)
})
test('XO failure is recorded as failed with a redacted reason', async () => {
  const f = liveFixture({ createVm: async () => { throw new Error('XAPI SR_FULL /secret/path') } })
  const result = await (await f.bridge.conversation(f.xo)).decide('p1', 'approve')
  assert.equal(result.status, 'failed')
  assert.deepEqual(f.commands.at(-1), { owner: 'alice', session: f.commands.at(-1).session, action: 'complete', id: 'p1', vm_id: null, error: 'xo_create_failed' })
})
test('turning live creation off blocks approval of a live proposal', async () => {
  const f = liveFixture(); f.config.live_creation = false
  await assert.rejects((await f.bridge.conversation(f.xo)).decide('p1', 'approve'), /assistant_unavailable/)
  assert.deepEqual(f.commands.map(m => m.action), ['get'])
  assert.equal(f.seen.created.length, 0)
})
test('switched off: no chat turn starts', async () => {
  const f = liveFixture(); f.config.enabled = false
  const c = await f.bridge.conversation(f.xo)
  await assert.rejects(c.send('x', 'en'), /assistant_unavailable/)
  assert.equal(f.seen.engine.length, 0)
})
test('a refused request is offered to the next turn and every turn audits the engine reasons', async () => {
  const seen = []
  const engine = async message => {
    seen.push(message.refused)
    return seen.length === 1 ? { kind: 'refusal', text: 'no', decisions: { laya: { intent: { choice: 'other', p: 0.63 } } } }
      : { kind: 'clarify', text: 'which?', options: ['a'], decisions: { rule: 'vague_request' } }
  }
  const f = fixture({ engine, readConfig: async () => ({ enabled: true, engine: 'laya' }) })
  const c = await f.bridge.conversation(f.xo)
  await c.send('alamalinux up to date with docker', 'en')
  await c.send('ok, create a new one.', 'en')
  await c.send('debian', 'en')
  assert.deepEqual(seen, [null, 'alamalinux up to date with docker', null])
  const begins = f.commands.filter(m => m.action === 'begin')
  assert.equal(begins[0].decision.kind, 'refusal'); assert.equal(begins[0].decision.laya.intent.p, 0.63)
  assert.equal(begins[1].decision.rule, 'vague_request')
})

test('model health: ready, starting while loading, down on a bad, slow or oversized answer, off when not set up', async () => {
  const serve = handler => new Promise(done => { const server = createServer(handler).listen(0, '127.0.0.1', () => done(server)) })
  const cases = [['ready', (q, a) => a.end('{"status":"ok"}')], ['starting', (q, a) => { a.statusCode = 503; a.end('{}') }],
    ['down', (q, a) => a.end('not json')], ['down', (q, a) => a.end('x'.repeat(100000))], ['down', () => {}]]
  for (const [expected, handler] of cases) {
    const server = await serve(handler)
    try { assert.equal(await probeModel({ url: 'http://127.0.0.1:' + server.address().port }, 300), expected) }
    finally { server.closeAllConnections(); server.close() }
  }
  assert.equal(await probeModel(null), 'off')
  // Only loopback services are probed; anything else reads as down without a request.
  assert.equal(await probeModel({ url: 'http://192.0.2.1:8765' }), 'down')
  assert.equal(await probeModel({ url: 'https://127.0.0.1:8765' }), 'down')
  assert.equal(await probeModel({ url: 42 }), 'down')
})

test('state reports both models while switched on, and none while off', async () => {
  const xo = fixture().xo
  const probed = []
  const probe = async service => { probed.push(service); return service ? 'ready' : 'off' }
  const on = await state(xo, { readConfig: async () => ({ enabled: true, engine: 'laya', laya: { url: 'http://127.0.0.1:8765' }, slm: null }), probe })
  assert.deepEqual(on.models, { slm: 'off', laya: 'ready' })
  assert.deepEqual(probed, [null, { url: 'http://127.0.0.1:8765' }])
  const off = await state(xo, { readConfig: async () => ({ enabled: false, laya: { url: 'http://127.0.0.1:8765' } }), probe })
  assert.equal(off.models, null); assert.equal(probed.length, 2)
  await assert.rejects(state({ apiContext: { permission: 'read' } }, { readConfig: async () => ({ enabled: true }), probe }))
})
