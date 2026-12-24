import { spawn } from 'node:child_process'
import { get as httpGet } from 'node:http'
import { readFile, rename, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { networkInterfaces } from 'node:os'
import { createBuildJob } from './xoa-hl-build-job.mjs'
import { readInventory } from './xoa-hl-xo-inventory.mjs'
import { buildVmCreateParams, VmCreateRejected } from './xoa-hl-vm-create-params.mjs'

const DATABASE = '/var/lib/xoa-hl/assistant/proposals.sqlite'
const CONFIG = '/etc/xoa-hl/assistant.json'
const COMMAND = '/usr/libexec/xoa-hl/assistant/xoa-hl-proposal-command.py'
const ENGINE = '/usr/libexec/xoa-hl/assistant/xoa-hl-laya-engine.py'
const BUILD_AGENT = '/usr/libexec/xoa-hl/assistant/xoa-hl-build-agent.py'
const READ_WAIT_MS = 30000
// Windows checks over SSH can take several minutes on a busy machine.
const AGENT_TIMEOUTS = { prepare: 30000, probe: 300000, plan: 240000, apply: 960000, finish: 300000 }
const LOCALES = new Set(['en', 'fr', 'ja', 'de', 'es'])
const unavailable = () => { throw new Error('assistant_unavailable') }
const identity = value => typeof value === 'string' && value.length > 0 && value.length <= 256
// Creation is real unless an administrator opts out with "live_creation": false.
export const liveCreation = config => config?.live_creation !== false
const options = value => Array.isArray(value) && value.length > 0 && value.length <= 64 && value.every(identity) ? [...value] : null
function actor(xo) {
  const { user, permission, connection } = xo.apiContext ?? {}
  if (!user || !identity(user.id) || permission !== 'admin' || user.permission !== 'admin' ||
      !connection || connection.get('user_id', undefined) !== user.id) unavailable()
  return { owner: user.id, connection }
}
export async function loadConfig() {
  try {
    const raw = await readFile(CONFIG)
    const value = raw.length <= 16384 ? JSON.parse(raw) : null
    return value !== null && typeof value === 'object' && !Array.isArray(value) ? value : null
  } catch { return null }
}
export async function enabled() { return (await loadConfig())?.enabled === true }

// The on/off switch rewrites only `enabled`, atomically; other settings stay as the admin left them.
export async function saveEnabled(value) {
  const config = await loadConfig()
  if (config === null || typeof value !== 'boolean') unavailable()
  const temporary = CONFIG + '.' + randomBytes(8).toString('hex')
  await writeFile(temporary, JSON.stringify({ ...config, enabled: value }, null, 2) + '\n', { mode: 0o644, flag: 'wx' })
  await rename(temporary, CONFIG)
}

// Fixed executable and arguments; private stdin contains trusted identity and
// fresh inventory. No shell, bearer token or browser-supplied state path.
export function proposalCommand(message) { return runPython(COMMAND, message, 10000, 131072) }

// Engine: stdlib Python that may reach only the loopback Laya and SLM services. Abortable by Stop.
// The SLM answers in about 10 s on an AVX-only CPU, so the turn allows two minutes.
export function engineCommand(message, signal) { return runPython(ENGINE, message, 120000, 262144, signal) }

// Build agent: SSH checks on the job's VM and guarded repair choices. Fixed script, one op per process.
export function buildAgentCommand(message) { return runPython(BUILD_AGENT, message, AGENT_TIMEOUTS[message.op] ?? 30000, 262144) }

// The address the new VM greets so the appliance learns its IP; admins can pin it in the config.
export function applianceAddress(config) {
  const pinned = config?.build?.appliance_address
  if (typeof pinned === 'string' && /^\d{1,3}(\.\d{1,3}){3}$/.test(pinned)) return pinned
  for (const items of Object.values(networkInterfaces())) {
    for (const item of items ?? []) if (item.family === 'IPv4' && !item.internal) return item.address
  }
  return null
}

function runPython(script, message, timeout, limit, signal) {
  const input = JSON.stringify(message)
  if (Buffer.byteLength(input) > 8 * 1024 * 1024 + 65536 || signal?.aborted) return Promise.reject(new Error('assistant_unavailable'))
  return new Promise((resolve, reject) => {
    const chunks = []
    let size = 0, failed = false
    const child = spawn('/usr/bin/python3', ['-I', script], { env: { PATH: '/usr/bin:/bin', LANG: 'C.UTF-8' }, stdio: ['pipe', 'pipe', 'ignore'] })
    const timer = setTimeout(() => { failed = true; child.kill('SIGKILL') }, timeout)
    signal?.addEventListener('abort', () => { failed = true; child.kill('SIGKILL') }, { once: true })
    const fail = () => { failed = true; child.kill('SIGKILL') }
    child.on('error', () => { clearTimeout(timer); reject(new Error('assistant_unavailable')) })
    child.stdin.on('error', fail)
    child.stdout.on('data', bytes => {
      size += bytes.length
      if (size > limit) fail()
      else chunks.push(bytes)
    })
    child.on('close', code => {
      clearTimeout(timer)
      try {
        if (failed || code !== 0) unavailable()
        const response = JSON.parse(Buffer.concat(chunks).toString('utf8'))
        if (response.ok !== true || !response.result || typeof response.result !== 'object') unavailable()
        resolve(response.result)
      } catch { reject(new Error('assistant_unavailable')) }
    })
    child.stdin.end(input)
  })
}

// This boundary does not select the goose transport. begin/attachWorker are
// private supervisor methods; the API patch only exposes status/get/decide/cancel.
const defaultCreateVm = (xo, connection, params) => xo.callApiMethod(connection, 'vm.create', params)

const defaultCallXo = (xo, connection, method, params) => xo.callApiMethod(connection, method, params)

// Engine reasons for the audit; reduced to kind and rule when too large.
export function auditDecision(decided) {
  const full = { kind: String(decided?.kind ?? ''), ...(decided?.decisions && typeof decided.decisions === 'object' ? decided.decisions : {}) }
  const encoded = JSON.stringify(full)
  return encoded && encoded.length <= 6000 ? full : { kind: full.kind, rule: typeof full.rule === 'string' ? full.rule : null }
}

export function createBridge({ isEnabled = enabled, readConfig = loadConfig, command = proposalCommand, inventory = readInventory,
  engine = engineCommand, createVm = defaultCreateVm, callXo = defaultCallXo, buildAgent = buildAgentCommand,
  buildJob = createBuildJob, address = applianceAddress, maxSessions = 64 } = {}) {
  const sessions = new WeakMap()
  // Build jobs outlive a chat turn; keyed by proposal ID, read back only after the store's ownership check.
  const jobs = new Map()
  const gates = new WeakMap()
  const observed = new WeakSet(), disconnected = new WeakSet()
  let count = 0, collecting = 0
  async function acquire(xo) {
    const { owner, connection } = actor(xo)
    if (disconnected.has(connection)) unavailable()
    let state = sessions.get(connection)
    if (state && (state.closed || state.owner !== owner)) { await state.close('disconnected'); state = undefined }
    if (!await isEnabled()) {
      if (state) await state.close('disabled')
      unavailable()
    }
    // Recheck after configuration I/O; sign-out may have run concurrently.
    if (disconnected.has(connection) || actor(xo).owner !== owner) unavailable()
    if (state) return state
    if (count >= maxSessions) unavailable()
    const session = randomBytes(32).toString('hex')
    // previous: last proposed spec; waiting: its ID while still pending; question: the open template question.
    // refused: the last refused request, so "create a new one" right after it can build that request.
    let active = null, closed = false, queue = Promise.resolve(), previous = null, waiting = null, question = null, refused = null
    // guessed: the request of the last plan whose OS the assistant chose, so "Debian instead" re-plans it.
    let guessed = null
    const pending = new Set()
    const serial = fn => {
      const result = queue.then(fn)
      queue = result.catch(() => {})
      return result
    }
    const auth = async () => {
      if (closed || disconnected.has(connection) || actor(xo).owner !== owner || actor(xo).connection !== connection || !await isEnabled()) unavailable()
      const user = await xo.getUser(owner)
      if (closed || user?.permission !== 'admin' || actor(xo).owner !== owner) unavailable()
    }
    const call = (action, args) => command({ owner, session, action, ...args })
    const collect = async () => {
      // Two reads at a time; a third waits up to 30 s for a free slot instead of failing.
      for (const deadline = Date.now() + READ_WAIT_MS; collecting >= 2;) {
        if (Date.now() > deadline || closed) unavailable()
        await new Promise(resolve => setTimeout(resolve, 100))
      }
      collecting++
      try { return await inventory(xo) } finally { collecting-- }
    }
    // Runs XO's own vm.create on the approver's connection, so XO permission checks and logs apply.
    // Cloud-init plan: create and boot through the build job, then let it install, test and repair in the background.
    const executeBuild = async (id, execution, template, snapshot) => {
      const config = await readConfig() ?? {}
      const hosts = snapshot?.data?.hosts ?? []
      const largest = Math.max(1024, ...hosts.map(host => host.memory_total_mb ?? 0))
      const job = buildJob({ proposalId: id, request: execution.request ?? '', spec: execution.spec, bindings: execution.resource_ids,
        templateDisks: template?.disks, xo, auth, config, applianceAddress: address(config),
        memoryCapMb: Math.min(8192, Math.floor(largest / 2)),
        callApi: (method, params) => method === 'vm.create' ? createVm(xo, connection, params) : callXo(xo, connection, method, params),
        agent: buildAgent, record: (event, detail) => call('build', { id, event, detail }) })
      let vmId = null, reason = null
      try { await auth(); vmId = await job.create() } catch (error) { reason = error?.reason ?? 'xo_create_failed' }
      const result = await call('complete', { id, vm_id: vmId, error: vmId === null ? reason : null })
      if (vmId === null) return result
      jobs.set(id, job)
      await call('build', { id, event: 'build_started', detail: { job_id: job.id, vm_id: vmId } }).catch(() => {})
      void job.run()
      return { ...result, status: 'building', build: job.view() }
    }
    const execute = async (id, execution, snapshot) => {
      let vmId = null, reason = null
      try {
        const template = snapshot?.data?.templates?.find(item => item.id === execution?.resource_ids?.template)
        if (execution?.spec?.software) return await executeBuild(id, execution, template, snapshot)
        const { params } = buildVmCreateParams({ proposalId: id, spec: execution.spec, bindings: execution.resource_ids, templateDisks: template?.disks })
        await auth()
        const created = await createVm(xo, connection, params)
        if (typeof created !== 'string' || !created) throw new Error('no vm id')
        vmId = created
      } catch (error) { reason = error instanceof VmCreateRejected ? error.reason : 'xo_create_failed' }
      return call('complete', { id, vm_id: vmId, error: vmId === null ? reason : null })
    }
    const revoke = async reason => {
      const turn = active
      if (turn === null) return
      // Commit the durable revocation before worker cleanup or acknowledgment.
      if (!turn.revoked) { await call('revoke', { turn_id: turn.id, reason }); turn.revoked = true }
      if (turn.stop) await turn.stop()
      if (active === turn) active = null
    }
    // Shared by the Build button and a chat confirmation; runs inside the serial queue.
    const decideNow = async (id, decision, fresh = null) => {
      await auth()
      if (!identity(id) || !['approve', 'reject'].includes(decision)) unavailable()
      if (active?.stop) unavailable()
      // Check ownership and pending state before any expensive platform read.
      const plan = await call('get', { id })
      if (plan.status !== 'pending' || !['propose_only', 'live'].includes(plan.mode)) unavailable()
      // Turning live creation off after proposing blocks approval instead of silently dry-running.
      if (plan.mode === 'live' && decision === 'approve' && !liveCreation(await readConfig())) unavailable()
      let snapshot = null
      if (decision === 'approve') snapshot = fresh ?? await collect()
      await auth()
      if (waiting === id) waiting = null
      const result = await call('decide', { id, decision, snapshot })
      if (result.status === 'executing') {
        const { execution, ...visible } = result
        return execute(visible.id, execution, snapshot)
      }
      await auth()
      return result
    }
    state = {
      owner,
      get closed() { return closed },
      begin(request) { return serial(async () => {
        await auth()
        if (typeof request !== 'string' || !request.trim() || request.length > 16384) unavailable()
        await revoke('cancelled')
        const result = await call('begin', { request })
        if (!identity(result.turn_id)) unavailable()
        active = { id: result.turn_id }
        try { await auth() } catch { await revoke('disconnected'); unavailable() }
        return Object.freeze({ owner, session, request, turn_id: active.id, database: DATABASE })
      }) },
      attachWorker(turnId, stop) {
        if (closed || !active || active.revoked || active.id !== turnId || active.stop || typeof stop !== 'function') unavailable()
        active.stop = stop
      },
      workerFinished(turnId) {
        if (active?.id === turnId) active.stop = null
      },
      get(id) { return serial(async () => {
        await auth()
        if (!identity(id)) unavailable()
        const result = await call('get', { id })
        await auth()
        const job = jobs.get(id)
        return job ? { ...result, build: job.view() } : result
      }) },
      decide(id, decision) { return serial(() => decideNow(id, decision)) },
      // One chat turn: fresh inventory and engine decision. A confirmation builds the waiting plan;
      // anything else revokes it, then the store validates the new proposal.
      send(request, locale) {
        const controller = new AbortController()
        pending.add(controller)
        return serial(async () => {
          if (controller.signal.aborted) unavailable()
          await auth()
          if (typeof request !== 'string' || !request.trim() || request.length > 16384) unavailable()
          const config = await readConfig()
          if (config?.enabled !== true) unavailable()
          try {
            const snapshot = await collect()
            await auth()
            const decided = await engine({ request, locale: LOCALES.has(locale) ? locale : 'en', inventory: snapshot,
              previous, previous_request: guessed, proposal_pending: waiting !== null, pending: question, refused,
              laya: config.laya ?? null, slm: config.slm ?? null }, controller.signal)
            if (controller.signal.aborted) unavailable()
            const reply = { kind: decided.kind, text: typeof decided.text === 'string' ? decided.text : '', proposal: null, rejected: null }
            if (decided.kind === 'confirm' && waiting !== null) {
              // The administrator's own reply approves the plan shown to them, exactly like the Build button.
              const id = waiting
              try { reply.proposal = await decideNow(id, 'approve', snapshot) } catch {
                reply.proposal = await call('get', { id }).catch(() => null)
                if (reply.proposal?.status === 'pending') reply.proposal = null
                if (!reply.proposal) reply.rejected = 'proposal_unavailable'
              }
              await auth()
              return reply
            }
            await revoke('cancelled')
            waiting = null
            // The turn and audit keep the whole exchange: the original request, then the answer.
            const earlier = question?.request ?? (decided.decisions?.os_swap ? guessed : null)
            const asked = (earlier ? earlier + '\n' + request : request).slice(0, 16384)
            const begun = await call('begin', { request: asked, decision: auditDecision(decided) })
            if (!identity(begun.turn_id)) unavailable()
            active = { id: begun.turn_id }
            if (decided.kind === 'clarify') question = { request: question?.request ?? request, options: options(decided.options) ?? [] }
            else if (decided.kind !== 'nothing_pending') question = null
            if (decided.kind === 'refusal') refused = request.slice(0, 8192)
            else if (decided.kind !== 'nothing_pending') refused = null
            if (decided.kind !== 'proposal' && decided.kind !== 'nothing_pending') guessed = null
            if (decided.kind === 'proposal') {
              // The SLM turn can outlast the store's 30 s freshness window: validate against a new read.
              const fresh = await collect()
              await auth()
              const outcome = await call('propose', { turn_id: begun.turn_id, request: asked, spec: decided.spec,
                snapshot: fresh, live: liveCreation(config), replaces: null })
              if (outcome.proposal) {
                reply.proposal = outcome.proposal; previous = decided.spec; waiting = outcome.proposal.id
                guessed = decided.decisions?.os_guess ? asked : null
              }
              else reply.rejected = typeof outcome.rejected === 'string' ? outcome.rejected : 'proposal_unavailable'
            }
            await auth()
            return reply
          } finally { pending.delete(controller) }
        }).finally(() => pending.delete(controller))
      },
      cancel() {
        // Stop the engine at once; the queued revocation then runs after the aborted turn.
        for (const controller of pending) controller.abort()
        return serial(async () => { await auth(); await revoke('cancelled'); return { cancelled: true } })
      },
      close(reason = 'disconnected') {
        closed = true
        return serial(async () => {
          // A failed durable revocation remains retryable; no success is sent.
          await revoke(reason)
          if (sessions.get(connection) === state) { sessions.delete(connection); count-- }
        })
      },
    }
    sessions.set(connection, state); count++
    return state
  }
  function conversation(xo) {
    const { connection } = actor(xo)
    // Observe synchronously, before configuration/queue awaits, so a close
    // during acquisition cannot create an orphaned conversation afterward.
    if (!observed.has(connection)) {
      observed.add(connection)
      connection.once('close', () => {
        disconnected.add(connection)
        const state = sessions.get(connection)
        if (state) void state.close().catch(() => {})
      })
    }
    const next = (gates.get(connection) ?? Promise.resolve()).then(() => acquire(xo))
    gates.set(connection, next.catch(() => {}))
    return next
  }
  return { conversation }
}

const bridge = createBridge()
export const conversation = xo => bridge.conversation(xo)

// One loopback model service: off (not set up), ready, starting (503 while loading) or down.
// /health needs no key on laya-serve or llama-server, so no key file is read here.
export function probeModel(service, timeout = 2000) {
  if (service === null || service === undefined) return Promise.resolve('off')
  let url
  try { url = new URL(service.url) } catch { return Promise.resolve('down') }
  const host = url.hostname.replace(/^\[|\]$/g, '')
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost', '::1'].includes(host)) return Promise.resolve('down')
  return new Promise(resolve => {
    const request = httpGet({ host, port: url.port || 80, path: '/health', agent: false, timeout }, response => {
      const chunks = []
      let size = 0
      response.on('data', bytes => { size += bytes.length; if (size <= 4096) chunks.push(bytes); else request.destroy() })
      response.on('end', () => {
        if (response.statusCode === 503) return resolve('starting')
        try { resolve(response.statusCode === 200 && JSON.parse(Buffer.concat(chunks).toString('utf8'))?.status === 'ok' ? 'ready' : 'down') } catch { resolve('down') }
      })
      response.on('error', () => resolve('down'))
    })
    request.on('timeout', () => request.destroy())
    request.on('error', () => resolve('down'))
    // Any other early end (aborted body, destroyed socket) counts as down; a settled promise ignores it.
    request.on('close', () => resolve('down'))
  })
}

// Admin-only state and switch; reports the package as installed even when switched off.
// models: health of the language model (slm) and decision model (laya), only while switched on.
export async function state(xo, { readConfig = loadConfig, probe = probeModel } = {}) {
  actor(xo)
  const config = await readConfig()
  const on = config?.enabled === true
  const [slm, laya] = on ? await Promise.all([probe(config.slm ?? null), probe(config.laya ?? null)]) : []
  return { installed: true, enabled: on, chat_available: on && config?.engine === 'laya',
    live_execution_available: on && liveCreation(config), mode: liveCreation(config) ? 'live' : 'propose_only',
    models: on ? { slm, laya } : null }
}
export async function setEnabled(xo, value) {
  actor(xo)
  await saveEnabled(value)
  return state(xo)
}
