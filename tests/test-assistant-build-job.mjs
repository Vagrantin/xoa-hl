// Build loop: guard on XO calls, budgets, happy and repair paths. XO and the agent are fakes.
import assert from 'node:assert/strict'
import { createBuildJob, allowedStep, GuardRefused } from '../SOURCES/xoa-hl-build-job.mjs'

const GIB = 1024 ** 3
const spec = { name: 'web-01', template: 'debian-13-cloud', vcpus: 1, memory_mb: 1024, disk_gb: 3, sr: 'Local storage', network: 'LAN',
  tags: ['xoa-hl-assistant'], software: { family: 'debian', packages: ['nginx'], services: ['nginx'], ports: [80], hard_ports: [] } }
const bindings = { host: 'h1', template: 't1', sr: 'sr1', network: 'n1' }
const templateDisks = [{ userdevice: '0', size_bytes: 3 * GIB, sr_id: 'sr1' }]

function harness(script, jobSpec = spec) {
  const vms = new Map(), calls = [], records = []
  let clock = 0, created = 0
  const xo = { getObject: (id) => { const vm = vms.get(id) ?? (id === 'vif-1' ? { MAC: 'aa:bb:cc:dd:ee:ff' } : null); if (!vm) throw new Error('no object'); return vm } }
  vms.set('victim', { tags: ['production'], power_state: 'Running' })
  const callApi = async (method, params) => {
    calls.push([method, params])
    if (method === 'vm.create') { const id = `vm-${++created}`; vms.set(id, { tags: params.tags, power_state: 'Running', VIFs: ['vif-1'], addresses: {} }); return id }
    if (method === 'vm.delete') vms.delete(params.id)
    return true
  }
  const agent = async message => script(message, { vms, calls })
  const job = createBuildJob({ proposalId: 'p1', request: 'debian web server', spec: jobSpec, bindings, templateDisks, xo, callApi, agent,
    record: async (event, detail) => records.push([event, detail]), auth: async () => {}, config: { build: { admin_ssh_keys: ['ssh-ed25519 AAAAadmin'] } }, applianceAddress: '192.168.0.60',
    clock: () => clock, sleep: async ms => { clock += ms } })
  return { job, vms, calls, records }
}

// Happy path: installing, then all checks pass.
{
  let probes = 0, statusAtFinish = null
  const { job, calls, records } = harness(message => {
    if (message.op === 'prepare') { assert.equal(message.appliance_address, '192.168.0.60'); assert.deepEqual(message.admin_keys, ['ssh-ed25519 AAAAadmin']); return { cloud_config: '#cloud-config\n{}\n', admin_access: false } }
    if (message.op === 'probe') return ++probes < 3 ? { phase: 'installing', ip: '192.168.0.80' } : { phase: 'checked', ip: '192.168.0.80', ok: true, checks: [] }
    // The account is closed before the page may show "ready".
    if (message.op === 'finish') { statusAtFinish = job.view().status; return { revoked: true } }
    throw new Error('unexpected ' + message.op)
  })
  await job.create()
  const [method, params] = calls[0]
  assert.equal(method, 'vm.create')
  assert.equal(params.bootAfterCreate, true)
  assert.match(params.cloudConfig, /^#cloud-config\n/)
  assert.ok(params.tags.some(tag => /^xoa-hl-job=[a-f0-9]{32}$/.test(tag)))
  await job.run()
  const view = job.view()
  assert.equal(view.status, 'ready'); assert.equal(view.ip, '192.168.0.80'); assert.equal(view.terminal, true)
  assert.ok(records.some(([event]) => event === 'build_ready'))
  assert.notEqual(statusAtFinish, 'ready')
}

// Repair path: a failed service check, the agent installs a corrected package, then passes.
{
  let probes = 0, applied = null
  const { job } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#cloud-config\n{}\n' }
    if (message.op === 'probe') return ++probes === 1
      ? { phase: 'checked', ip: '192.168.0.80', ok: false, checks: [{ check: 'service nginx', ok: false, hard: true }] }
      : { phase: 'checked', ip: '192.168.0.80', ok: true, checks: [] }
    if (message.op === 'plan') return { action: 'install_packages', packages: ['nginx-light'], services: ['nginx'], reason: 'retry', guard: { decision: 'allow', p: 0.9 } }
    if (message.op === 'apply') { applied = message.step; return { ok: true } }
    return {}
  })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'ready')
  assert.deepEqual(applied.packages, ['nginx-light'])
  assert.equal(job.view().steps.find(step => step.kind === 'decision').action, 'install_packages')
  // The page names what a step installs.
  assert.deepEqual(job.view().steps.filter(step => step.kind !== 'created' && step.kind !== 'passed').map(step => [step.kind, step.packages, step.services]),
    [['decision', ['nginx-light'], ['nginx']], ['applied', ['nginx-light'], ['nginx']]])
}

// A repair replaces only the failing name; the next probe is told a repair ran.
{
  let probes = 0, second = null
  const twoPackages = structuredClone(spec)
  twoPackages.software.packages = ['nginx', 'php']
  const { job } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#cloud-config\n{}\n' }
    if (message.op === 'probe' && ++probes === 1) {
      assert.equal(message.repaired, false)
      return { phase: 'checked', ip: '192.168.0.80', ok: false, checks: [{ check: 'package nginx', ok: true, hard: true }, { check: 'package php', ok: false, hard: true }] }
    }
    if (message.op === 'probe') { second = structuredClone(message); return { phase: 'checked', ip: '192.168.0.80', ok: true, checks: [] } }
    if (message.op === 'plan') return { action: 'install_packages', packages: ['php-fpm'], services: [], guard: { decision: 'allow', p: 0.9 } }
    if (message.op === 'apply') return { ok: true }
    return {}
  }, twoPackages)
  await job.create(); await job.run()
  assert.equal(job.view().status, 'ready')
  assert.equal(second.repaired, true)
  assert.deepEqual(second.spec.software.packages, ['nginx', 'php-fpm'])
  assert.deepEqual(twoPackages.software.packages, ['nginx', 'php'])
}

// The agent's give_up (for example a Laya veto) ends the build as failed, VM kept.
{
  const { job, calls } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#cloud-config\n{}\n' }
    if (message.op === 'probe') return { phase: 'checked', ip: '192.168.0.80', ok: false, checks: [] }
    if (message.op === 'plan') return { action: 'give_up', refused: 'laya_denied', proposed: 'install_packages' }
    return {}
  })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'failed'); assert.equal(job.view().reason, 'laya_denied')
  assert.ok(!calls.some(([method]) => method === 'vm.delete'))
}

// Recreate deletes only the job's own, never reachable VM and builds a new one with fresh keys.
{
  let prepared = 0
  const { job, calls, vms, records } = harness(message => {
    if (message.op === 'prepare') { prepared++; return { cloud_config: '#cloud-config\n{}\n' } }
    if (message.op === 'probe') return prepared === 1 ? { phase: 'no_ssh', ip: '192.168.0.80' } : { phase: 'checked', ip: '192.168.0.81', ok: true, checks: [] }
    if (message.op === 'plan') return { action: 'recreate_vm', packages: [], services: [] }
    return {}
  })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'ready'); assert.equal(prepared, 2)
  assert.deepEqual(calls.find(([method]) => method === 'vm.delete')[1], { id: 'vm-1', deleteDisks: true })
  assert.ok(vms.has('victim'))
  assert.ok(records.some(([event, detail]) => event === 'vm_replaced' && detail.vm_id === 'vm-2'))
}

// Windows gets a longer reach window before the first repair step.
{
  let probes = 0
  const { job } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#ps1_sysnative\n' }
    if (message.op === 'probe') { probes++; return probes < 80 ? { phase: 'no_ssh', ip: '192.168.0.80' } : { phase: 'checked', ip: '192.168.0.80', ok: true, checks: [] } }
    if (message.op === 'plan') return { action: 'give_up', packages: [], services: [] }
    return {}
  }, { ...spec, software: { family: 'windows', packages: ['web-server'], services: [], ports: [] } })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'ready')
}

// A VM that never shows an address is given up on once the waits run out, with a bounded number of probes.
{
  let probes = 0
  const { job } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#cloud-config\n{}\n' }
    if (message.op === 'probe') { probes++; return { phase: 'no_address' } }
    if (message.op === 'plan') return { action: 'wait', packages: [], services: [] }
    return {}
  })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'failed')
  assert.ok(probes < 400, `probes ${probes}`)
}

// The guard refuses an XO call on a VM that no longer carries this job's tag.
{
  const { job, calls, vms } = harness(message => {
    if (message.op === 'prepare') return { cloud_config: '#cloud-config\n{}\n' }
    if (message.op === 'probe') { vms.get('vm-1').tags = ['production']; return { phase: 'checked', ok: false, checks: [] } }
    if (message.op === 'plan') return { action: 'reboot_vm', packages: [], services: [] }
    return {}
  })
  await job.create(); await job.run()
  assert.equal(job.view().status, 'failed'); assert.equal(job.view().reason, 'guard_ownership')
  assert.ok(!calls.some(([method]) => method === 'vm.restart'))
}

// Budgets mirrored in the bridge.
assert.equal(allowedStep({ action: 'reboot_vm' }, [{ action: 'reboot_vm' }, { action: 'reboot_vm' }]), 'repeated_step')
assert.equal(allowedStep({ action: 'recreate_vm' }, [{ action: 'recreate_vm' }], 'no_address'), 'recreate_budget')
assert.equal(allowedStep({ action: 'recreate_vm' }, [], 'checked'), 'recreate_reachable')
assert.equal(allowedStep({ action: 'recreate_vm' }, [], 'no_login'), null)
assert.equal(allowedStep({ action: 'install_packages', packages: ['mysql-server'] }, [{ action: 'install_packages', packages: ['mysql-server'], ok: false }]), 'no_progress')
assert.equal(allowedStep({ action: 'install_packages', packages: ['default-mysql-server'] }, [{ action: 'install_packages', packages: ['mysql-server'], ok: false }]), null)
assert.equal(allowedStep({ action: 'delete_host' }, []), 'unknown_step')
assert.equal(allowedStep({ action: 'install_packages', packages: ['x; rm -rf /'] }, []), 'invalid_step')
assert.equal(allowedStep({ action: 'wait' }, Array(6).fill({ action: 'x' })), 'step_budget')
assert.equal(allowedStep({ action: 'install_packages', packages: ['nginx'] }, []), null)
assert.ok(new GuardRefused('x') instanceof Error)

console.log('build job tests passed')
