/**
 * acp-sandbox: an ACP session router for dsh.
 *
 * This plugin replaces the stock ACP bridge row (`acp`). Every session/new
 * spawns a dedicated child dsh process with its own profile directory under
 * the shared DSH_HOME plus the project overlay, and all session traffic is
 * routed to the owning child. A plugin installed inside one session is
 * therefore invisible to every other session: isolation by process boundary.
 *
 * The wire API is dsh's by construction: `initialize` is relayed from a real
 * dsh child, and every session response, update and permission request is
 * produced by a real dsh child running the stock `@deepseek-ai/dsh-acp`
 * bridge. `session/load` (which dsh rejects) is translated into spawning a
 * child and issuing `session/resume` on it.
 */
import { spawn } from 'node:child_process'
import { createInterface } from 'node:readline'
import { randomUUID } from 'node:crypto'
import { appendFileSync, createWriteStream, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

export const name = 'acp-sandbox'

const DSH_HOME = process.env.DSH_HOME ?? join(homedir(), '.dsh')
const STATE_PATH = join(DSH_HOME, 'sandbox-state.json')
const LOG_DIR = join(DSH_HOME, 'logs', 'sandbox-children')

const BOOT_TIMEOUT = 240_000
const CALL_TIMEOUT = 120_000
const PROMPT_TIMEOUT = 900_000

const logLine = (kind, data) => {
  try {
    appendFileSync(join(DSH_HOME, 'logs', 'sandbox-root.log'),
      JSON.stringify({ time: Date.now(), kind, data }) + '\n')
  } catch { /* logging must never break serving */ }
}

const dshEntry = () => process.argv[1]

class Child {
  constructor(profile, extraArgs) {
    this.profile = profile
    this.stderr = createWriteStream(join(LOG_DIR, `${profile}.log`), { flags: 'a' })
    this.proc = spawn(dshEntry(), ['--profile', profile, ...extraArgs], {
      env: process.env,
      stdio: ['pipe', 'pipe', 'pipe'],
    })
    this.proc.stderr.pipe(this.stderr)
    this.nextId = 1
    this.pending = new Map()
    this.sessionId = undefined
    this.onNotification = () => {}
    this.onRequest = () => {}
    this.dead = false
    this.proc.on('exit', () => {
      this.dead = true
      for (const waiter of this.pending.values()) {
        clearTimeout(waiter.timer)
        waiter.reject(new Error(`acp-sandbox: child ${profile} exited`))
      }
      this.pending.clear()
      logLine('child-exit', { profile })
    })
    const rl = createInterface({ input: this.proc.stdout })
    rl.on('line', (line) => this.handleLine(line))
  }

  handleLine(line) {
    line = line.trim()
    if (!line) return
    let msg
    try { msg = JSON.parse(line) } catch { return }
    if ('id' in msg && ('result' in msg || 'error' in msg)) {
      const waiter = this.pending.get(msg.id)
      if (waiter !== undefined) {
        this.pending.delete(msg.id)
        clearTimeout(waiter.timer)
        if ('error' in msg) waiter.reject(new Error(String(msg.error?.message ?? msg.error)))
        else waiter.resolve(msg.result)
      }
      return
    }
    if ('id' in msg && 'method' in msg) {
      this.onRequest(this, msg)
      return
    }
    this.onNotification(this, msg)
  }

  send(obj) {
    if (!this.dead) this.proc.stdin.write(JSON.stringify(obj) + '\n')
  }

  request(method, params, timeout = CALL_TIMEOUT) {
    return new Promise((resolve, reject) => {
      if (this.dead) {
        reject(new Error(`acp-sandbox: child ${this.profile} is gone`))
        return
      }
      const id = this.nextId++
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`acp-sandbox: child ${this.profile}: ${method} timed out`))
      }, timeout)
      this.pending.set(id, { resolve, timer, reject })
      this.send({ jsonrpc: '2.0', id, method, params: params ?? {} })
    })
  }

  respond(id, result) {
    this.send({ jsonrpc: '2.0', id, result })
  }

  stop() {
    try { this.proc.stdin.end() } catch { /* already closed */ }
    const proc = this.proc
    const killTimer = setTimeout(() => { try { proc.kill('SIGKILL') } catch { /* gone */ } }, 8_000)
    proc.once('exit', () => clearTimeout(killTimer))
  }
}

export function apply(ctx, config = {}) {
  const childPatch = typeof config.childPatch === 'string' ? config.childPatch : undefined
  const profileFrom = typeof config.profileFrom === 'string' ? config.profileFrom : 'acp'
  const extraArgs = childPatch !== undefined ? ['--patch', childPatch] : []

  mkdirSync(LOG_DIR, { recursive: true })

  const children = new Map()      // sessionId -> Child
  const registry = new Map()      // sessionId -> { profile, cwd }
  const upstreamPending = new Map() // our request id -> { child, childId }
  let upstreamId = 1_000_000
  let pilot = undefined
  let pilotInitialize = undefined

  const loadRegistry = () => {
    try {
      for (const [sid, entry] of Object.entries(JSON.parse(readFileSync(STATE_PATH, 'utf8')))) {
        registry.set(sid, entry)
      }
    } catch { /* absent or unreadable state starts empty */ }
  }
  const saveRegistry = () => {
    try { writeFileSync(STATE_PATH, JSON.stringify(Object.fromEntries(registry), null, 1)) } catch { /* best effort */ }
  }
  loadRegistry()

  const writeUpstream = (obj) => { process.stdout.write(JSON.stringify(obj) + '\n') }
  const respond = (id, result) => writeUpstream({ jsonrpc: '2.0', id, result })
  const respondError = (id, message) =>
    writeUpstream({ jsonrpc: '2.0', id, error: { code: -32603, message } })

  const createProfile = (profile) => new Promise((resolve, reject) => {
    const proc = spawn(dshEntry(), ['--profile', profile, '--from-default-profile', profileFrom, '--dump-config'], {
      env: process.env, stdio: ['ignore', 'ignore', 'pipe'],
    })
    let err = ''
    proc.stderr.on('data', (chunk) => { err += String(chunk) })
    proc.on('exit', (code) => {
      if (code === 0) resolve()
      else reject(new Error(`acp-sandbox: profile creation failed: ${err.slice(0, 300)}`))
    })
  })

  const wire = (child) => {
    child.onNotification = (_child, msg) => writeUpstream(msg)
    child.onRequest = (owner, msg) => {
      upstreamId += 1
      const id = upstreamId
      upstreamPending.set(id, { child: owner, childId: msg.id })
      logLine('forward-request', { profile: owner.profile, method: msg.method })
      writeUpstream({ ...msg, id })
    }
    return child
  }

  const ensurePilot = async () => {
    if (pilot !== undefined) return pilot
    const profile = 'sandbox-pilot'
    if (!existsSync(join(DSH_HOME, 'profiles', profile))) await createProfile(profile)
    pilot = wire(new Child(profile, extraArgs))
    pilotInitialize = await pilot.request('initialize', { protocolVersion: 1, clientCapabilities: {} }, BOOT_TIMEOUT)
    logLine('pilot-ready', { profile })
    return pilot
  }

  const run = (handler, msg) => {
    handler(msg).catch((error) => {
      respondError(msg.id, `sandbox: ${String(error?.message ?? error)}`)
    })
  }

  const handleInitialize = async (msg) => {
    await ensurePilot()
    respond(msg.id, pilotInitialize)
  }

  const handleSessionNew = async (msg) => {
    const params = msg.params ?? {}
    const profile = 'sess-' + randomUUID().slice(0, 8)
    await createProfile(profile)
    const child = wire(new Child(profile, extraArgs))
    await child.request('initialize', { protocolVersion: 1, clientCapabilities: {} }, BOOT_TIMEOUT)
    const result = await child.request('session/new', params, BOOT_TIMEOUT)
    const sessionId = result.sessionId
    child.sessionId = sessionId
    children.set(sessionId, child)
    registry.set(sessionId, { profile, cwd: params.cwd })
    saveRegistry()
    logLine('session-new', { session: sessionId, profile })
    respond(msg.id, result)
  }

  const handleSessionResume = async (msg) => {
    const params = msg.params ?? {}
    const sessionId = params.sessionId
    if (children.has(sessionId)) {
      respondError(msg.id, `sandbox: session is already active: ${sessionId}`)
      return
    }
    const entry = registry.get(sessionId)
    const profile = entry !== undefined ? entry.profile : 'sess-' + randomUUID().slice(0, 8)
    if (entry === undefined) await createProfile(profile)
    const child = wire(new Child(profile, extraArgs))
    await child.request('initialize', { protocolVersion: 1, clientCapabilities: {} }, BOOT_TIMEOUT)
    // session/load is translated to a fresh child plus session/resume.
    const result = await child.request('session/resume', params, BOOT_TIMEOUT)
    child.sessionId = sessionId
    children.set(sessionId, child)
    if (entry === undefined) {
      registry.set(sessionId, { profile, cwd: params.cwd })
      saveRegistry()
    }
    logLine('session-resume', { session: sessionId, profile, via: msg.method })
    respond(msg.id, result)
  }

  const handleSessionList = async (msg) => {
    const child = children.size > 0 ? children.values().next().value : await ensurePilot()
    const result = await child.request('session/list', msg.params ?? {})
    const liveIds = new Set(children.keys())
    if (Array.isArray(result?.sessions)) {
      result.sessions = result.sessions.filter((s) => !liveIds.has(s.sessionId))
    }
    respond(msg.id, result)
  }

  const forwardSession = async (msg) => {
    const params = msg.params ?? {}
    const child = children.get(params.sessionId)
    if (child === undefined) {
      respondError(msg.id, `sandbox: no live session: ${params.sessionId}`)
      return
    }
    const timeout = msg.method === 'session/prompt' ? PROMPT_TIMEOUT : CALL_TIMEOUT
    const result = await child.request(msg.method, params, timeout)
    respond(msg.id, result)
    if (msg.method === 'session/close') {
      children.delete(params.sessionId)
      child.stop()
      logLine('session-closed', { session: params.sessionId })
    }
  }

  const forwardNotification = (msg) => {
    const child = children.get(msg.params?.sessionId)
    if (child !== undefined) child.send(msg)
  }

  const dispatch = (msg) => {
    if ('id' in msg && ('result' in msg || 'error' in msg)) {
      const waiter = upstreamPending.get(msg.id)
      if (waiter !== undefined) {
        upstreamPending.delete(msg.id)
        const answer = 'result' in msg ? msg.result : { outcome: { outcome: 'cancelled' } }
        waiter.child.respond(waiter.childId, answer)
      }
      return
    }
    const method = msg.method
    if (method === 'initialize') { run(handleInitialize, msg); return }
    if (method === 'authenticate') { respond(msg.id, {}); return }
    if (method === 'session/new') { run(handleSessionNew, msg); return }
    if (method === 'session/load' || method === 'session/resume') { run(handleSessionResume, msg); return }
    if (method === 'session/list') { run(handleSessionList, msg); return }
    if (typeof method === 'string' && method.startsWith('session/')) {
      if ('id' in msg) run(forwardSession, msg)
      else forwardNotification(msg)
      return
    }
    if ('id' in msg) respondError(msg.id, `sandbox: method not found: ${method}`)
  }

  const rl = createInterface({ input: process.stdin })
  rl.on('line', (line) => {
    line = line.trim()
    if (!line) return
    let msg
    try { msg = JSON.parse(line) } catch { return }
    try { dispatch(msg) } catch (error) {
      if ('id' in msg) respondError(msg.id, `sandbox: ${String(error?.message ?? error)}`)
    }
  })

  const disposeAll = () => {
    for (const child of children.values()) child.stop()
    children.clear()
    if (pilot !== undefined) pilot.stop()
    logLine('sandbox-exit', { children: children.size })
    return Promise.resolve()
  }
  ctx.effect(() => disposeAll, 'acp-sandbox.children')
}
