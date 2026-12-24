import { messages, language } from './locales.mjs'

const FIELDS = ['name', 'template', 'vcpus', 'memory_mb', 'disk_gb', 'host', 'sr', 'network', 'tags']
const STATUSES = new Set(['pending', 'approved_dry_run', 'rejected', 'expired', 'invalidated', 'superseded', 'executing', 'created', 'failed',
  'building', 'ready', 'build_failed'])
const LIVE_ONLY = new Set(['executing', 'created', 'failed', 'building', 'ready', 'build_failed'])
const MADE = new Set(['created', 'building', 'ready', 'build_failed'])
const BUILD = new Set(['creating', 'booting', 'installing', 'testing', 'repairing', 'ready', 'failed', 'stopped'])
const validBuild = value => value === undefined || (value !== null && typeof value === 'object' && BUILD.has(value.status) &&
  Array.isArray(value.steps) && value.steps.length <= 64 && typeof value.terminal === 'boolean')
function validProposal(value) {
  if (!value || !['propose_only', 'live'].includes(value.mode) || typeof value.id !== 'string' || value.id.length < 16 ||
      !/^[a-f0-9]{64}$/.test(value.digest) || !Number.isFinite(value.expires_at) || !STATUSES.has(value.status) || !value.spec) return false
  // Only a live plan can report creation, and only a created plan may claim a VM.
  const live = value.mode === 'live'
  if (value.live_execution_available !== live || value.created !== MADE.has(value.status) || !validBuild(value.build) ||
      (!live && LIVE_ONLY.has(value.status)) || (live && value.status === 'approved_dry_run')) return false
  if (value.vm_id !== undefined && (!MADE.has(value.status) || typeof value.vm_id !== 'string')) return false
  if (Object.keys(value.spec).some(key => !FIELDS.includes(key) && key !== 'software')) return false
  for (const key of FIELDS.filter(k => k !== 'tags')) {
    if (!Object.hasOwn(value.spec, key)) return false
    if (['vcpus', 'memory_mb', 'disk_gb'].includes(key)) {
      if (!Number.isInteger(value.spec[key]) || value.spec[key] <= 0) return false
    } else if (typeof value.spec[key] !== 'string' || !value.spec[key]) return false
  }
  return value.spec.tags === undefined || (Array.isArray(value.spec.tags) && value.spec.tags.every(tag => typeof tag === 'string'))
}

// Transport-independent component. The host supplies an authenticated bridge;
// no network request, model execution or VM operation exists in this module.
// onPoll(id): optional; re-reads a plan while its build runs, so progress shows without a new message.
export function createAssistantPanel({ document, locale = 'en', enabled = false, onDecision, onPoll = null, pollMs = 5000,
  clock = Date.now, autoRefresh = true } = {}) {
  if (enabled !== true) return { element: null, destroy() {} }
  if (!document || typeof onDecision !== 'function') throw new Error('A document and authenticated decision handler are required')
  const lang = language(locale), text = messages[lang]
  const node = (tag, className, value) => {
    const result = document.createElement(tag)
    if (className) result.className = className
    if (value !== undefined) result.textContent = value
    return result
  }
  // Font Awesome icon from the XO stylesheet; decorative, so hidden from screen readers.
  const icon = name => { const result = node('i', 'fa fa-fw fa-' + name); result.setAttribute('aria-hidden', 'true'); return result }
  // XO card markup (Bootstrap 4 classes) so the page takes the XO theme; BEM classes keep the layout.
  const element = node('section', 'xoa-assistant')
  element.lang = lang
  element.setAttribute('aria-label', text.title)
  const chat = node('div', 'card xoa-assistant__chat')
  const header = node('header', 'card-header xoa-assistant__header')
  const heading = node('h2', 'xoa-assistant__title'); heading.append(icon('comments'), document.createTextNode(text.title))
  header.append(heading, node('p', 'text-muted', text.subtitle))
  const log = node('div', 'card-block xoa-assistant__log')
  log.setAttribute('role', 'log'); log.setAttribute('aria-live', 'polite')
  chat.append(header, log)
  const card = node('section', 'card xoa-assistant__proposal'); card.hidden = true
  const cardHeader = node('header', 'card-header')
  const cardTitle = node('h3', 'xoa-assistant__title'); cardTitle.append(icon('desktop'), document.createTextNode(text.proposal))
  cardHeader.append(cardTitle)
  const cardBody = node('div', 'card-block')
  const notice = node('p', 'alert alert-info xoa-assistant__notice', text.proposeOnly)
  const fields = node('dl', 'xoa-assistant__fields')
  const status = node('p', 'xoa-assistant__status'); status.setAttribute('role', 'status')
  const actions = node('div', 'xoa-assistant__actions')
  const approve = node('button', 'btn btn-primary xoa-assistant__approve', text.approve)
  const reject = node('button', 'btn btn-secondary xoa-assistant__reject', text.reject)
  approve.prepend(icon('play')); reject.prepend(icon('times'))
  approve.type = reject.type = 'button'
  approve.disabled = reject.disabled = true
  const progress = node('ol', 'xoa-assistant__build'); progress.hidden = true
  actions.append(approve, reject); cardBody.append(notice, fields, status, progress, actions)
  card.append(cardHeader, cardBody); element.append(chat, card)
  const follow = () => { log.scrollTop = log.scrollHeight }
  let proposal = null, busy = false, decisionEnabled = true, generation = 0, destroyed = false, response = null, poll = null
  const fill = (template, values) => template.replace(/\{(\w+)\}/g, (_, key) => String(values[key] ?? ''))
  // Build progress as plain text nodes; nothing from the server is parsed as HTML.
  const renderBuild = build => {
    progress.replaceChildren(); progress.hidden = !build
    if (!build) return
    progress.append(node('li', 'xoa-assistant__build-state', text.build[build.status] ?? build.status))
    for (const step of build.steps) {
      // Actions in the page language with their package or service names; the model's own reason stays in the audit log.
      const listed = step.action === 'restart_services' ? step.services : step.packages
      const names = Array.isArray(listed) ? listed : []
      const action = step.action ? fill(text.buildActions[step.action] ?? step.action, { names: names.slice(0, 7).join(', ') }).trim() : ''
      let line = fill(text.buildStep[step.kind] ?? step.kind, { action })
      if (step.refused) line += ' (' + fill(text.buildRefused, { reason: text.buildReasons[step.refused] ?? step.refused }) + ')'
      progress.append(node('li', '', line))
    }
    if (build.ip) progress.append(node('li', '', fill(text.buildIp, { ip: build.ip })))
    if (build.terminal && build.admin_access === false) progress.append(node('li', '', text.buildNoKey))
    if (build.reason) progress.append(node('li', '', fill(text.buildReason, { reason: text.buildReasons[build.reason] ?? build.reason })))
  }
  const schedulePoll = () => {
    if (poll !== null || destroyed || !onPoll || !proposal?.build || proposal.build.terminal) return
    const version = generation, id = proposal.id
    poll = setTimeout(async () => {
      poll = null
      try {
        const updated = await onPoll(id)
        if (destroyed || generation !== version || proposal?.id !== id || !validProposal(updated) || updated.id !== id) return
        proposal = JSON.parse(JSON.stringify(updated)); refresh(); renderBuild(proposal.build)
      } catch {}
      schedulePoll()
    }, pollMs)
    poll.unref?.()
  }
  const refresh = () => {
    if (destroyed || !proposal) return
    if (proposal.status === 'pending' && clock() >= proposal.expires_at * 1000) proposal.status = 'expired'
    const available = proposal.status === 'pending' && !busy && decisionEnabled
    approve.disabled = reject.disabled = !available
    if (busy) status.textContent = proposal.mode === 'live' ? text.creating : text.busy
    else status.textContent = text[proposal.status] ?? text.unavailable
  }
  const clearProposal = () => {
    generation++; proposal = null; busy = false
    if (poll !== null) { clearTimeout(poll); poll = null }
    card.hidden = true; approve.disabled = reject.disabled = true; renderBuild(null)
  }
  const showProposal = value => {
    clearProposal()
    if (!validProposal(value)) {
      card.hidden = false; fields.replaceChildren(); status.textContent = text.unavailable
      return false
    }
    proposal = JSON.parse(JSON.stringify(value))
    card.hidden = false; fields.replaceChildren()
    notice.textContent = proposal.mode !== 'live' ? text.proposeOnly : proposal.spec.software ? text.buildNotice : text.liveNotice
    for (const key of FIELDS) {
      if (key === 'tags' && !proposal.spec.tags?.length) continue
      fields.append(node('dt', '', text[key]), node('dd', '', key === 'tags' ? proposal.spec.tags.join(', ') : String(proposal.spec[key])))
    }
    if (proposal.spec.software?.packages?.length) fields.append(node('dt', '', text.software), node('dd', '', proposal.spec.software.packages.join(', ')))
    if (proposal.spec.software?.upgrade === true) fields.append(node('dt', '', text.updates), node('dd', '', text.upgradeAll))
    // A chat confirmation returns an already-built plan.
    if (proposal.vm_id) fields.append(node('dt', '', text.vm_id), node('dd', '', proposal.vm_id))
    renderBuild(proposal.build); refresh(); schedulePoll(); return true
  }
  const decide = async decision => {
    refresh()
    if (destroyed || busy || !decisionEnabled || !proposal || proposal.status !== 'pending') return
    const current = proposal.id, version = generation
    busy = true; refresh()
    try {
      // Identity and specification are intentionally absent. Server state binds
      // this opaque ID to the authenticated user/session and immutable plan.
      const updated = await onDecision(Object.freeze({ id: current, decision }))
      if (destroyed || generation !== version || proposal?.id !== current) return
      if (!validProposal(updated) || updated.id !== current || updated.digest !== proposal.digest ||
          FIELDS.some(key => JSON.stringify(updated.spec[key]) !== JSON.stringify(proposal.spec[key])) || updated.status === 'pending') throw new Error('Invalid decision response')
      proposal = JSON.parse(JSON.stringify(updated)); busy = false; refresh()
      if (proposal.vm_id) fields.append(node('dt', '', text.vm_id), node('dd', '', proposal.vm_id))
      renderBuild(proposal.build); schedulePoll()
    } catch {
      if (destroyed || generation !== version || proposal?.id !== current) return
      busy = false; refresh()
      if (proposal.status === 'pending') status.textContent = text.error
    }
  }
  approve.addEventListener('click', () => decide('approve'))
  reject.addEventListener('click', () => decide('reject'))
  const timer = autoRefresh ? setInterval(refresh, 1000) : null
  timer?.unref?.()
  return {
    // composeHost: where the chat controller puts its request form, under the conversation.
    element, composeHost: chat, showProposal, clearProposal, refresh,
    setDecisionEnabled(value) { decisionEnabled = value === true; refresh() },
    appendAssistantText(chunk) {
      if (destroyed) return
      if (!response) { response = node('p', 'xoa-assistant__message'); log.append(response) }
      response.append(document.createTextNode(String(chunk))); follow()
    },
    appendUserText(message) {
      if (destroyed) return
      response = null; clearProposal(); log.append(node('p', 'xoa-assistant__message xoa-assistant__message--user', String(message))); follow()
    },
    destroy() {
      destroyed = true; generation++
      if (timer !== null) clearInterval(timer)
      if (poll !== null) clearTimeout(poll)
      element.remove()
    },
  }
}
