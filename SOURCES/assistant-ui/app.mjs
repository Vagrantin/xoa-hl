import { createAssistantChat } from './chat.mjs'
import { messages, language } from './locales.mjs'

// Same-origin XO JSON-RPC over the existing /api/ WebSocket, signed in with the XO session cookie.
export function connectXo({ WebSocketImpl = WebSocket, location: here = location, cookie = () => document.cookie } = {}) {
  const socket = new WebSocketImpl(`${here.protocol === 'https:' ? 'wss' : 'ws'}://${here.host}/api/`)
  const waiting = new Map()
  let next = 0, closed = false
  const opened = new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true })
    socket.addEventListener('error', () => reject(new Error('connection_failed')), { once: true })
  })
  socket.addEventListener('message', ({ data }) => {
    let message
    try { message = JSON.parse(data) } catch { return }
    // Object notifications carry no id; only replies to our calls are handled.
    if (!message || message.id === undefined || !waiting.has(message.id)) return
    const { resolve, reject } = waiting.get(message.id)
    waiting.delete(message.id)
    if (message.error) reject(Object.assign(new Error(String(message.error.message ?? 'error')), { code: message.error.code }))
    else resolve(message.result)
  })
  socket.addEventListener('close', () => {
    closed = true
    for (const { reject } of waiting.values()) reject(new Error('connection_closed'))
    waiting.clear()
  })
  const raw = async (method, params = {}) => {
    await opened
    if (closed) throw new Error('connection_closed')
    const id = ++next
    socket.send(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
    return new Promise((resolve, reject) => waiting.set(id, { resolve, reject }))
  }
  const token = cookie().split(/;\s*/).find(item => item.startsWith('token='))?.slice(6)
  const signedIn = token ? raw('session.signIn', { token: decodeURIComponent(token) }) : Promise.reject(new Error('signed_out'))
  signedIn.catch(() => {})
  return { call: async (method, params) => { await signedIn; return raw(method, params) }, close: () => socket.close() }
}

// Converts the one-shot send reply into the chat controller's event stream.
// onTurn: called after every reply or failure, so the page can re-read the model status.
export function xoBridge(xo, lang, onTurn = () => {}) {
  const text = messages[lang]
  return {
    async send({ text: request, locale }, { signal, onEvent }) {
      let reply
      try { reply = await xo.call('xoaAssistant.send', { text: request, locale }) } finally { onTurn() }
      if (signal.aborted) return
      if (reply.text) onEvent({ type: 'text', text: reply.text.slice(0, 8192) })
      if (reply.rejected) {
        const reason = text.reasons[reply.rejected] ?? reply.rejected
        onEvent({ type: 'text', text: '\n' + text.rejectedReason.replace('{reason}', reason) })
      }
      if (reply.proposal) onEvent({ type: 'proposal', proposal: reply.proposal })
      onEvent({ type: 'done' })
    },
    cancel: () => xo.call('xoaAssistant.cancel'),
    decide: ({ id, decision }) => xo.call('xoaAssistant.decideProposal', { id, decision }),
    get: id => xo.call('xoaAssistant.getProposal', { id }),
  }
}

const STATES = ['ready', 'starting', 'down', 'off']
const ICONS = { ready: 'fa-circle text-success', starting: 'fa-circle text-warning', down: 'fa-circle text-danger', off: 'fa-circle-o text-muted' }

// What to expect when a model is missing; empty when both answer.
export function modelHint(models, text) {
  if (!models) return ''
  const slm = models.slm === 'ready', laya = models.laya === 'ready'
  return slm && laya ? '' : !slm && !laya ? text.modelHints.none : !slm ? text.modelHints.noSlm : text.modelHints.noLaya
}

// One icon and word per model in the bar, its role as a tooltip; colour is never the only sign.
export function renderModels({ document: doc, list, hint, models, text }) {
  list.replaceChildren(); list.hidden = !models
  hint.textContent = modelHint(models, text); hint.hidden = !hint.textContent
  hint.className = 'alert ' + (Object.values(models ?? {}).includes('down') ? 'alert-warning' : 'alert-info') + ' xoa-assistant-page__hint'
  if (!models) return
  for (const key of ['slm', 'laya']) {
    const value = STATES.includes(models[key]) ? models[key] : 'down'
    const item = doc.createElement('li')
    item.className = 'list-inline-item xoa-assistant-page__model xoa-assistant-page__model--' + value
    item.title = text.modelRoles[key]
    const icon = doc.createElement('i'); icon.className = 'fa fa-fw ' + ICONS[value]; icon.setAttribute('aria-hidden', 'true')
    item.append(icon, doc.createTextNode(text.modelLine.replace('{model}', text.models[key]).replace('{state}', text.modelStates[value])))
    list.append(item)
  }
}

export async function mount({ root, document: doc = document }) {
  const lang = language(doc.cookie.split(/;\s*/).find(item => item.startsWith('lang='))?.slice(5))
  const text = messages[lang]
  doc.documentElement.lang = lang
  const xo = connectXo()
  const node = (tag, className, value) => {
    const element = doc.createElement(tag)
    if (className) element.className = className
    if (value !== undefined) element.textContent = value
    return element
  }
  const bar = node('div', 'xoa-assistant-page__bar')
  const mode = node('p', 'text-muted xoa-assistant-page__mode')
  const toggle = node('button', 'btn btn-secondary xoa-assistant-page__toggle'); toggle.type = 'button'
  const body = node('div', 'xoa-assistant-page__body')
  const models = node('ul', 'list-inline xoa-assistant-page__models'); models.setAttribute('aria-label', text.modelsLabel)
  const hint = node('p', 'alert alert-info xoa-assistant-page__hint'); hint.setAttribute('role', 'status')
  bar.append(mode, models, toggle)
  // Inside XO the page header already shows the title; opened alone, the page shows its own.
  const view = doc.defaultView
  const framed = !!view && view.parent !== view
  root.replaceChildren(...(framed ? [] : [node('h1', 'xoa-assistant-page__title', text.pageTitle)]), bar, hint, body)
  let chat = null, current = null
  const showModels = state => renderModels({ document: doc, list: models, hint, models: state?.enabled ? state.models ?? null : null, text })
  // Re-reads only the model status; the conversation is never rebuilt by it.
  const refreshModels = async () => {
    if (!current?.enabled) return
    try { const state = await xo.call('xoaAssistant.getState'); if (current?.enabled && state?.enabled) showModels(state) } catch {}
  }
  const render = state => {
    current = state
    chat?.destroy(); chat = null; body.replaceChildren(); showModels(state)
    if (!state.installed) { bar.hidden = true; body.append(node('p', 'alert alert-warning xoa-assistant-page__notice', text.notInstalled)); return }
    bar.hidden = false
    toggle.textContent = state.enabled ? text.switchOff : text.switchOn
    toggle.onclick = async () => {
      toggle.disabled = true
      try { render(await xo.call('xoaAssistant.setEnabled', { enabled: !state.enabled })) } finally { toggle.disabled = false }
    }
    mode.textContent = state.enabled ? (state.live_execution_available ? text.liveMode : text.dryRunMode) : ''
    if (!state.enabled) { body.append(node('p', 'alert alert-info xoa-assistant-page__notice', text.offNotice)); return }
    chat = createAssistantChat({ document: doc, locale: lang, enabled: true, bridge: xoBridge(xo, lang, () => void refreshModels()) })
    body.append(chat.element)
  }
  try { render(await xo.call('xoaAssistant.getState')) } catch { render({ installed: false }) }
  setInterval(() => { if (!doc.hidden) void refreshModels() }, 30000)
}
