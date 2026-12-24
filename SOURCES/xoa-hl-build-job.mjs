// Build-and-test loop for one approved cloud-init VM (xcp-hl#80).
// The models only choose among the steps below. Every XO call goes through
// `guarded`, which accepts five methods and only on this job's own VM.
import { randomBytes } from 'node:crypto'
import { buildVmCreateParams } from './xoa-hl-vm-create-params.mjs'

const MINUTE = 60000
export const LIMITS = Object.freeze({ poll: 15000, reachMs: 12 * MINUTE, windowsReachMs: 35 * MINUTE, installMs: 30 * MINUTE, deadlineMs: 50 * MINUTE,
  maxSteps: 6, maxSame: 2, maxWait: 3, maxRecreate: 1, maxGrow: 2 })
const STEPS = new Set(['wait', 'install_packages', 'restart_services', 'reboot_vm', 'grow_memory', 'recreate_vm', 'give_up'])
const VM_METHODS = new Set(['vm.start', 'vm.restart', 'vm.stop', 'vm.set', 'vm.delete'])
const UNREACHABLE = new Set(['no_address', 'no_ssh', 'no_login'])
const WAITING = new Set([...UNREACHABLE, 'installing'])
const TERMINAL = new Set(['ready', 'failed', 'stopped'])

export class GuardRefused extends Error {}

// Same limits as the build agent's policy; the bridge never trusts the agent alone.
export function allowedStep(step, history, phase = null) {
  if (!step || !STEPS.has(step.action)) return 'unknown_step'
  if (step.action === 'give_up') return null
  const done = history.map(item => item.action)
  const count = action => done.filter(item => item === action).length
  if (history.length >= LIMITS.maxSteps) return 'step_budget'
  if (step.action !== 'wait' && count(step.action) >= LIMITS.maxSame) return 'repeated_step'
  if (step.action === 'wait' && count('wait') >= LIMITS.maxWait) return 'wait_budget'
  if (step.action === 'recreate_vm' && count('recreate_vm') >= LIMITS.maxRecreate) return 'recreate_budget'
  if (step.action === 'grow_memory' && count('grow_memory') >= LIMITS.maxGrow) return 'memory_budget'
  const names = value => Array.isArray(value) && value.length <= 4 && value.every(item => typeof item === 'string' && /^[a-z0-9][a-z0-9.+_-]{0,62}$/.test(item))
  if (!names(step.packages ?? []) || !names(step.services ?? [])) return 'invalid_step'
  if (step.action === 'install_packages' && !step.packages?.length) return 'no_packages'
  const same = (a, b) => a.length === b.length && a.every(item => b.includes(item))
  if (step.action === 'install_packages' && history.some(item => item.action === step.action && item.ok === false && same(item.packages ?? [], step.packages))) return 'no_progress'
  if (step.action === 'recreate_vm' && !UNREACHABLE.has(phase)) return 'recreate_reachable'
  return null
}

export function createBuildJob({ proposalId, request, spec: approved, bindings, templateDisks, xo, callApi, agent, record,
  auth, config = {}, applianceAddress = null, clock = Date.now, sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  memoryCapMb = 4096 }) {
  const jobId = randomBytes(16).toString('hex'), tag = `xoa-hl-job=${jobId}`
  const spec = structuredClone(approved)
  const view = { job_id: jobId, status: 'creating', phase: null, vm_id: null, ip: null, steps: [], checks: [], admin_access: null, reason: null }
  const history = []
  let stopped = false, started = 0, repaired = false
  const passed = (kind, name) => view.checks.some(check => check.check === `${kind} ${name}` && check.ok === true)
  // Each new name may replace one failing name; passing names and unreplaced failures stay checked.
  const merge = (current, kind, added, limit) => {
    const fresh = [...new Set(added)].filter(name => !current.includes(name))
    const dropped = new Set(current.filter(name => !passed(kind, name)).slice(0, fresh.length))
    return [...current.filter(name => !dropped.has(name)), ...fresh].slice(0, limit)
  }

  // Package and service names a step acts on, shown on the page; at most 4 and 3, as the policy allows.
  const named = step => ({ packages: (Array.isArray(step.packages) ? step.packages : []).filter(p => typeof p === 'string').slice(0, 4),
    services: (Array.isArray(step.services) ? step.services : []).filter(p => typeof p === 'string').slice(0, 3) })
  const note = async (kind, detail = {}) => {
    view.steps.push({ at: Math.round(clock() / 1000), kind, ...detail })
    if (view.steps.length > 64) view.steps.shift()
    await record('build_step', { kind, ...detail }).catch(() => {})
  }
  // The only way this job reaches XO. A model cannot name a VM: the target is always view.vm_id.
  const guarded = async (method, params) => {
    await auth()
    if (method === 'vm.create') return callApi('vm.create', params)
    if (!VM_METHODS.has(method) || params?.id !== view.vm_id) throw new GuardRefused('guard_target')
    const vm = xo.getObject(view.vm_id, 'VM')
    if (!vm || !Array.isArray(vm.tags) || !vm.tags.includes(tag)) throw new GuardRefused('guard_ownership')
    return callApi(method, params)
  }
  const vmFacts = () => {
    try {
      const vm = xo.getObject(view.vm_id, 'VM')
      const addresses = Object.entries(vm?.addresses ?? {}).filter(([key]) => /\/ipv4\//.test(key) || /^\d+\/ip$/.test(key)).map(([, value]) => value)
      const vif = vm?.VIFs?.length ? xo.getObject(vm.VIFs[0], 'VIF') : null
      return { power: vm?.power_state ?? null, addresses, mac: vif?.MAC ?? null }
    } catch { return { power: null, addresses: [], mac: null } }
  }
  const agentCall = (op, payload) => agent({ op, job_id: jobId, spec, ...payload })

  async function create() {
    view.status = 'creating'
    const prepared = await agentCall('prepare', { appliance_address: applianceAddress, admin_keys: config.build?.admin_ssh_keys ?? [] })
    view.admin_access = prepared.admin_access === true
    const { params } = buildVmCreateParams({ proposalId, spec: approved, bindings, templateDisks, cloudConfig: prepared.cloud_config, jobTag: tag })
    params.memory = spec.memory_mb * 1024 ** 2
    const id = await guarded('vm.create', params)
    if (typeof id !== 'string' || !id) throw new Error('no vm id')
    view.vm_id = id; view.ip = null; started = clock(); repaired = false
    view.status = 'booting'
    return id
  }

  async function waitHalted(ms) {
    const end = clock() + ms
    while (clock() < end) { if (vmFacts().power === 'Halted') return true; await sleep(5000) }
    return false
  }

  async function execute(step, entry) {
    if (step.action === 'wait') return sleep(MINUTE)
    if (step.action === 'install_packages' || step.action === 'restart_services') {
      const result = await agentCall('apply', { step, ip: view.ip })
      // A repair replaces only names whose check failed; passing requirements stay checked.
      if (step.action === 'install_packages' && result.ok) spec.software.packages = merge(spec.software.packages, 'package', step.packages, 4)
      if (step.action === 'restart_services' && result.ok && step.services?.length) spec.software.services = merge(spec.software.services, 'service', step.services, 3)
      if (result.ok) repaired = true
      Object.assign(entry, { ok: result.ok === true, detail: typeof result.detail === 'string' ? result.detail.slice(-160) : '' })
      return note('applied', { action: step.action, ok: result.ok === true, ...named(step) })
    }
    if (step.action === 'reboot_vm') {
      if (view.ip) await agentCall('apply', { step: { action: 'reboot' }, ip: view.ip }).catch(() => {})
      else await guarded('vm.restart', { id: view.vm_id, force: true })
      started = clock()
      return
    }
    if (step.action === 'grow_memory') {
      const target = Math.min(spec.memory_mb * 2, memoryCapMb)
      if (target <= spec.memory_mb) throw new GuardRefused('memory_cap')
      if (view.ip) await agentCall('apply', { step: { action: 'poweroff' }, ip: view.ip }).catch(() => {})
      if (!await waitHalted(2 * MINUTE)) await guarded('vm.stop', { id: view.vm_id, force: true })
      await guarded('vm.set', { id: view.vm_id, memory: target * 1024 ** 2 })
      await guarded('vm.start', { id: view.vm_id })
      spec.memory_mb = target; started = clock()
      return
    }
    if (step.action === 'recreate_vm') {
      const old = view.vm_id
      await guarded('vm.delete', { id: old, deleteDisks: true })
      await agentCall('finish', {}).catch(() => {})
      await create()
      await record('vm_replaced', { old_vm_id: old, vm_id: view.vm_id })
    }
  }

  async function finish(status, reason = null) {
    // Revoke the build account on the VM and drop the job keys first: "ready" means the account is closed.
    if (view.vm_id) await agentCall('finish', { ip: view.ip }).catch(() => {})
    view.status = status; view.reason = reason; view.phase = null
    await record(status === 'ready' ? 'build_ready' : 'build_failed', { reason, vm_id: view.vm_id, ip: view.ip,
      checks: view.checks, steps: history }).catch(() => {})
  }

  async function run() {
    const begin = clock()
    try {
      await note('created', { vm_id: view.vm_id })
      while (true) {
        if (stopped) return await finish('stopped', 'stopped_by_admin')
        const facts = vmFacts()
        const probe = await agentCall('probe', { addresses: facts.addresses, mac: facts.mac, repaired })
        view.phase = probe.phase; if (probe.ip) view.ip = probe.ip
        if (probe.phase === 'installing') view.status = 'installing'
        else if (probe.phase === 'checked') { view.status = 'testing'; view.checks = probe.checks }
        if (probe.phase === 'checked' && probe.ok === true) { await note('passed', { ip: view.ip }); return await finish('ready') }
        const elapsed = clock() - started
        // Windows first boot (specialize, cloudbase-init, rename, reboot) takes longer to reach SSH.
        const reachMs = approved.software?.family === 'windows' ? LIMITS.windowsReachMs : LIMITS.reachMs
        const patient = WAITING.has(probe.phase) && elapsed < (probe.phase === 'installing' ? LIMITS.installMs : reachMs)
        if (clock() - begin > LIMITS.deadlineMs) return await finish('failed', 'deadline')
        if (patient) { await sleep(LIMITS.poll); continue }
        view.status = 'repairing'
        const step = await agentCall('plan', { request, phase: probe.phase, checks: probe.checks ?? [], history,
          laya: config.laya ?? null, slm: config.slm ?? null, memory_cap_mb: memoryCapMb })
        const refusal = step.action === 'give_up' ? null : allowedStep(step, history, probe.phase)
        await note('decision', { action: refusal ? 'give_up' : step.action, ...(refusal ? {} : named(step)), proposed: step.proposed ?? null, refused: refusal ?? step.refused ?? null,
          reason: typeof step.reason === 'string' ? step.reason.slice(0, 160) : null, guard: step.guard ?? null, text: step.text ?? null })
        if (refusal || step.action === 'give_up') return await finish('failed', refusal ?? step.refused ?? 'model_gave_up')
        const entry = { action: step.action, packages: step.packages ?? [], services: step.services ?? [] }
        history.push(entry)
        await execute(step, entry)
      }
    } catch (error) {
      await finish('failed', error instanceof GuardRefused ? error.message : 'build_error').catch(() => {})
    }
  }

  return {
    get id() { return jobId },
    view: () => structuredClone({ ...view, terminal: TERMINAL.has(view.status) }),
    create,
    run,
    stop() { stopped = true },
  }
}
