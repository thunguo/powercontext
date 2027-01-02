/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import powercontextPi from '../extensions/powercontext.ts'
import {
  createSessionCaptureController,
  getProcessPausedCaptureSessions,
} from '../src/capture-state.ts'
import { PowerContextClient } from '../src/client.ts'
import { handlePcCommand } from '../src/commands.ts'
import { GUIDANCE } from '../src/guidance.ts'
import type { PluginRuntime } from '../src/recall.ts'

type EventHandler = (event: Record<string, unknown>, context: Record<string, unknown>) => Promise<unknown> | unknown
type CommandHandler = (args: string, context: Record<string, unknown>) => Promise<void>
type ToolDefinition = {
  name: string
  execute: (
    toolCallId: string,
    params: Record<string, unknown>,
    signal: AbortSignal | undefined,
    onUpdate: unknown,
    context: Record<string, unknown>,
  ) => Promise<{ details: Record<string, unknown> }>
}

const DEMO_A = 'We normally release on Wednesday'
const DEMO_B = 'What if we moved to Thursday?'
const DEMO_C = 'Friday is confirmed for the release'

interface InstalledExtension {
  handlers: Map<string, EventHandler>
  commands: Map<string, CommandHandler>
  tools: Map<string, ToolDefinition>
}

function installExtension(): InstalledExtension {
  const handlers = new Map<string, EventHandler>()
  const commands = new Map<string, CommandHandler>()
  const tools = new Map<string, ToolDefinition>()
  powercontextPi({
    on: (event: string, handler: EventHandler) => handlers.set(event, handler),
    registerCommand: (name: string, definition: { handler: CommandHandler }) => commands.set(name, definition.handler),
    registerTool: (tool: ToolDefinition) => tools.set(tool.name, tool),
    registerProvider: vi.fn(),
  } as never)
  return { handlers, commands, tools }
}

function makeContext(
  sessionId: string,
  options: {
    notifications?: Array<{ message: string; level: 'info' | 'error' }>
    hasUI?: boolean
    confirm?: () => Promise<boolean>
    isIdle?: () => boolean
    branch?: unknown[]
  } = {},
) {
  const notifications = options.notifications ?? []
  return {
    cwd: '/workspace/repo',
    hasUI: options.hasUI ?? true,
    isIdle: options.isIdle ?? (() => true),
    ui: {
      confirm: options.confirm ?? (async () => true),
      notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
    },
    sessionManager: {
      getSessionId: () => sessionId,
      getBranch: () => options.branch ?? [],
    },
  }
}

function makeServerFetch(options: { recallContent?: string } = {}) {
  const captured: Array<{ content: string; session_id: string }> = []
  const prepares: string[] = []
  const flushes: string[] = []
  const remembers: Array<{ kind: string; text: string }> = []
  const searches: string[] = []
  let position = 0

  const fetch = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    const pathname = new URL(String(url)).pathname
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined
    if (pathname === '/v1/scope-bindings/resolve') {
      return Response.json({ scope_id: 'project:release' })
    }
    if (pathname === '/v1/context/prepare') {
      prepares.push(String(body?.query ?? ''))
      return Response.json(
        options.recallContent
          ? {
              schema: 'powercontext.prepared-context.v1',
              status: 'ready',
              content: options.recallContent,
              content_bytes: Buffer.byteLength(options.recallContent, 'utf8'),
            }
          : { schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 },
      )
    }
    if (pathname === '/v1/sources/content') {
      position += 1
      const metadata = (body?.metadata ?? {}) as Record<string, unknown>
      captured.push({ content: String(body?.content ?? ''), session_id: String(metadata.session_id ?? '') })
      return Response.json({ position })
    }
    if (pathname === '/v1/memory/flush') {
      flushes.push(String(body?.scope_id ?? ''))
      return Response.json({
        status: 'processed',
        previous_cursor: 0,
        current_cursor: position,
        high_watermark: position,
        processed_source_count: position,
        remaining_work: false,
      })
    }
    if (pathname === '/v1/memory/search') {
      searches.push(String(body?.query ?? ''))
      return Response.json({ items: [{ text: DEMO_A }] })
    }
    if (pathname === '/v1/memory/remember') {
      remembers.push({ kind: String(body?.kind ?? ''), text: String(body?.text ?? '') })
      return Response.json({ entry: { text: body?.text } })
    }
    throw new Error(`unexpected request: ${pathname}`)
  })

  return { fetch, captured, prepares, flushes, remembers, searches }
}

async function runTurn(
  ext: InstalledExtension,
  ctx: ReturnType<typeof makeContext>,
  prompt: string,
  options: { rawText?: string; images?: unknown[] } = {},
) {
  await ext.handlers.get('input')?.(
    { type: 'input', text: options.rawText ?? prompt, images: options.images, source: 'rpc' },
    ctx,
  )
  const result = await ext.handlers.get('before_agent_start')?.(
    { type: 'before_agent_start', prompt, images: options.images, systemPrompt: 'Base' },
    ctx,
  )
  await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)
  return result
}

afterEach(() => {
  getProcessPausedCaptureSessions().clear()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('Pi session capture pause and resume', () => {
  it('captures A and C once each, never backfills B, keeps recall working, and isolates a second session', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch({ recallContent: 'Earlier release note' })
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const session1 = makeContext('session-release-1', { notifications })
    const session2 = makeContext('session-release-2', { notifications })
    const runCommand = async (args: string, ctx = session1) => {
      await ext.commands.get('pc')?.(args, ctx)
    }

    // Submit A (active)
    const recallA = await runTurn(ext, session1, DEMO_A)
    expect(recallA).toEqual({
      systemPrompt: `Base\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nEarlier release note`,
    })

    // Pause session 1
    await runCommand('capture pause')
    await runCommand('capture status')
    expect(notifications[0]?.level).toBe('info')
    expect(notifications[0]?.message).toContain('paused for this session')
    expect(notifications[1]?.message).toContain('Automatic prompt capture: paused (this session)')

    // Submit B while paused -> recall still runs, capture and flush queue receive nothing
    const flushesBeforeB = server.flushes.length
    const recallB = await runTurn(ext, session1, DEMO_B)
    expect(recallB).toEqual({
      systemPrompt: `Base\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nEarlier release note`,
    })
    await ext.handlers.get('session_before_compact')?.({ reason: 'manual', signal: new AbortController().signal }, session1)
    expect(server.flushes.length).toBe(flushesBeforeB)
    expect(server.captured.map((item) => item.content)).toEqual([DEMO_A])

    // Second session stays independent (configured default: active)
    await runTurn(ext, session2, 'Session two note')
    expect(server.captured).toEqual([
      { content: DEMO_A, session_id: 'session-release-1' },
      { content: 'Session two note', session_id: 'session-release-2' },
    ])

    // Resume session 1 and submit C -> C captured once, B never backfilled
    await runCommand('capture resume')
    await runTurn(ext, session1, DEMO_C)
    await ext.handlers.get('session_shutdown')?.({ reason: 'quit' }, session1)

    expect(server.prepares).toEqual([DEMO_A, DEMO_B, 'Session two note', DEMO_C])
    expect(server.captured).toEqual([
      { content: DEMO_A, session_id: 'session-release-1' },
      { content: 'Session two note', session_id: 'session-release-2' },
      { content: DEMO_C, session_id: 'session-release-1' },
    ])
  })

  it('handles idempotent pause/resume, read-only offline status, help text, and invalid subcommands', async () => {
    const fetch = vi.fn(async () => {
      throw new TypeError('server unreachable')
    })
    const resolveScope = vi.fn(async () => {
      throw new Error('server unreachable')
    })
    const runtime: PluginRuntime = {
      client: new PowerContextClient({ baseUrl: 'http://127.0.0.1:8000', requestTimeoutMs: 1000, fetch }),
      config: {
        baseUrl: 'http://127.0.0.1:8000',
        allowInsecureHttp: false,
        scopeId: undefined,
        authorization: undefined,
        capturePrompts: true,
        promptRecall: true,
        requestTimeoutMs: 1000,
        httpBudgetMs: 4000,
        maxBytes: 8000,
        flushOnCapture: false,
        flushMaxCalls: 4,
        diagnostics: 'off',
      },
      resolveScope,
      captureControl: createSessionCaptureController(new Set<string>()),
    }
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-offline', { notifications })

    // Status offline before pause
    await handlePcCommand('capture status', runtime, ctx)
    expect(notifications.at(-1)).toMatchObject({
      level: 'info',
      message: expect.stringContaining('Automatic prompt capture: active'),
    })
    expect(notifications.at(-1)?.message).toContain('Host history, model requests, and independent Gateway capture follow their own settings.')

    // Pause twice (idempotent)
    await handlePcCommand('capture pause', runtime, ctx)
    expect(notifications.at(-1)?.message).toContain('Automatic prompt capture paused for this session.')
    await handlePcCommand('capture pause', runtime, ctx)
    expect(notifications.at(-1)?.message).toContain('already paused for this session')

    // Status does not mutate state
    await handlePcCommand('capture status', runtime, ctx)
    expect(notifications.at(-1)?.message).toContain('Automatic prompt capture: paused (this session)')
    expect(runtime.captureControl?.isPaused('session-offline')).toBe(true)

    // Invalid subcommands show usage without changing state
    for (const bad of ['capture', 'capture toggle', 'capture pause now', 'capture status extra']) {
      await handlePcCommand(bad, runtime, ctx)
      expect(notifications.at(-1)).toEqual({
        message: 'Usage: /pc capture <pause|resume|status>',
        level: 'error',
      })
      expect(runtime.captureControl?.isPaused('session-offline')).toBe(true)
    }

    // Resume twice (idempotent)
    await handlePcCommand('capture resume', runtime, ctx)
    expect(notifications.at(-1)?.message).toContain('Automatic prompt capture resumed for this session.')
    await handlePcCommand('capture resume', runtime, ctx)
    expect(notifications.at(-1)?.message).toContain('already active for this session')

    // Unknown top-level /pc subcommand advertises capture control
    await handlePcCommand('bogus', runtime, ctx)
    expect(notifications.at(-1)).toEqual({
      message: 'Unknown /pc subcommand. Try doctor, search, remember, flush, stats, or capture <pause|resume|status>.',
      level: 'error',
    })

    // Zero HTTP / scope resolution calls occurred while Server was offline
    expect(resolveScope).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('snapshots turn-start eligibility so in-flight turns before pause finish and in-flight paused turns stay skipped', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    let releasePrepareA!: () => void
    let releasePrepareB!: () => void
    let prepareCount = 0
    const captured: string[] = []
    const fetch = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      const pathname = new URL(String(url)).pathname
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined
      if (pathname === '/v1/scope-bindings/resolve') return Response.json({ scope_id: 'project:release' })
      if (pathname === '/v1/context/prepare') {
        prepareCount += 1
        if (prepareCount === 1) await new Promise<void>((resolve) => { releasePrepareA = resolve })
        if (prepareCount === 2) await new Promise<void>((resolve) => { releasePrepareB = resolve })
        return Response.json({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 })
      }
      if (pathname === '/v1/sources/content') {
        captured.push(String(body?.content ?? ''))
        return Response.json({ position: captured.length })
      }
      if (pathname === '/v1/memory/flush') {
        return Response.json({
          status: 'processed', previous_cursor: 0, current_cursor: captured.length,
          high_watermark: captured.length, processed_source_count: captured.length, remaining_work: false,
        })
      }
      throw new Error(`unexpected request: ${pathname}`)
    })
    vi.stubGlobal('fetch', fetch)

    const ext = installExtension()
    const ctx = makeContext('session-inflight')

    // Start A (unpaused), then pause while A is still awaiting prepare_context
    const turnA = runTurn(ext, ctx, DEMO_A)
    await vi.waitFor(() => expect(releasePrepareA).toBeTypeOf('function'))
    await ext.commands.get('pc')?.('capture pause', ctx)
    releasePrepareA()
    await turnA
    expect(captured).toEqual([DEMO_A])

    // Start B (paused), then resume while B is still awaiting prepare_context
    const turnB = runTurn(ext, ctx, DEMO_B)
    await vi.waitFor(() => expect(releasePrepareB).toBeTypeOf('function'))
    await ext.commands.get('pc')?.('capture resume', ctx)
    releasePrepareB()
    await turnB
    expect(captured).toEqual([DEMO_A])

    // Submit C after resume -> captured
    await runTurn(ext, ctx, DEMO_C)
    expect(captured).toEqual([DEMO_A, DEMO_C])
  })

  it('does not backfill a paused prompt when resumed during pre-prompt automatic compaction', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-compact-resume')

    await runTurn(ext, ctx, DEMO_A)
    await ext.commands.get('pc')?.('capture pause', ctx)

    // B arrives while paused, enters pre-prompt compaction, and user resumes before summary returns
    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_B, source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)
    await ext.commands.get('pc')?.('capture resume', ctx)
    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: DEMO_B, systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    // Subsequent C after resume is captured normally
    await runTurn(ext, ctx, DEMO_C)

    expect(server.captured.map((item) => item.content)).toEqual([DEMO_A, DEMO_C])
  })

  it('lets an unpaused prompt finish capturing if paused during pre-prompt automatic compaction', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-compact-pause')

    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_A, source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)
    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: DEMO_A, systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    // Next turn B is paused and skipped
    await runTurn(ext, ctx, DEMO_B)

    expect(server.captured.map((item) => item.content)).toEqual([DEMO_A])
  })

  it('never captures a paused prompt when overlapping prompts start out of order during compaction', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-overlap')

    // Forward order: complete A, pause, submit W (compacts), resume, submit P; Pi starts P before W
    await runTurn(ext, ctx, DEMO_A)
    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_B, source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)
    await ext.commands.get('pc')?.('capture resume', ctx)
    await ext.handlers.get('input')?.({ type: 'input', text: 'Overlapping prompt P', source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)

    // P finishes compaction and starts before W
    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: 'Overlapping prompt P', systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    // W finishes compaction and starts second -> W MUST NOT be captured
    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: DEMO_B, systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    expect(server.captured.map((item) => item.content)).not.toContain(DEMO_B)

    // Reversed order: unpaused W compacts, pause, submit P (paused); Pi starts P before W -> P NEVER captured, W captured
    await ext.handlers.get('input')?.({ type: 'input', text: 'Unpaused W', source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)
    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.handlers.get('input')?.({ type: 'input', text: 'Paused P', source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)

    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: 'Paused P', systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: 'Unpaused W', systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    expect(server.captured.map((item) => item.content)).not.toContain('Paused P')
    expect(server.captured.map((item) => item.content)).toContain('Unpaused W')
  })

  it('never captures a paused template expansion even when another extension handles matching text during compaction', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-template-handled')

    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.handlers.get('input')?.({ type: 'input', text: '/release-template thursday', source: 'rpc' }, ctx)
    await ext.handlers.get('session_before_compact')?.({ reason: 'threshold', signal: new AbortController().signal }, ctx)
    await ext.commands.get('pc')?.('capture resume', ctx)

    // Another extension handles an input whose text matches the paused template's expansion
    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_B, source: 'rpc' }, ctx)
    // (handled -> no before_agent_start for that input)

    // Compaction completes and the expanded paused template reaches before_agent_start
    await ext.handlers.get('session_compact')?.({ reason: 'threshold' }, ctx)
    await ext.handlers.get('before_agent_start')?.({ type: 'before_agent_start', prompt: DEMO_B, systemPrompt: 'Base' }, ctx)
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    expect(server.captured).toEqual([])

    // Subsequent resumed prompt C captures cleanly
    await runTurn(ext, ctx, DEMO_C)
    expect(server.captured.map((item) => item.content)).toEqual([DEMO_C])
  })

  it('never captures a paused prompt when a later extension reuses an attachment list from a handled unpaused input', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-deferred-attachment')
    const sharedImages = [{ type: 'image', data: 'AAAA', mimeType: 'image/png' }]

    // Earlier unpaused input carries sharedImages and is handled by another extension
    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_B, images: sharedImages, source: 'rpc' }, ctx)

    // Pause, then submit a paused input; later extension attaches the previously saved sharedImages list
    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.handlers.get('input')?.({ type: 'input', text: DEMO_B, source: 'rpc' }, ctx)
    await ext.handlers.get('before_agent_start')?.(
      { type: 'before_agent_start', prompt: DEMO_B, images: sharedImages, systemPrompt: 'Base' },
      ctx,
    )
    await ext.handlers.get('agent_end')?.({ type: 'agent_end', messages: [] }, ctx)

    expect(server.captured).toEqual([])
  })

  it('captures C cleanly after a handled paused input with no compaction and ignores streaming steer inputs', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const ctx = makeContext('session-handled-nocmp')

    await ext.commands.get('pc')?.('capture pause', ctx)
    // Handled by another extension -> no before_agent_start
    await ext.handlers.get('input')?.({ type: 'input', text: '/preview-only', source: 'rpc' }, ctx)
    // Queued steer input while streaming -> ignored
    await ext.handlers.get('input')?.({ type: 'input', text: 'steer note', source: 'rpc', streamingBehavior: 'steer' }, ctx)

    await ext.commands.get('pc')?.('capture resume', ctx)
    await runTurn(ext, ctx, DEMO_C)

    expect(server.captured.map((item) => item.content)).toEqual([DEMO_C])
  })

  it('keeps pause state across /reload and switching away and back to the same session', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    // Pause Session 1
    const first = installExtension()
    const s1 = makeContext('session-persist-1')
    await first.commands.get('pc')?.('capture pause', s1)

    // Simulate switching to Session 2 (Pi tears down Session 1's extension and reloads it for Session 2)
    await first.handlers.get('session_shutdown')?.({ reason: 'resume' }, s1)
    const second = installExtension()
    const s2 = makeContext('session-persist-2')
    await runTurn(second, s2, 'Session two prompt')
    expect(server.captured).toEqual([{ content: 'Session two prompt', session_id: 'session-persist-2' }])

    // Switch back to Session 1 (Pi reloads extension again) -> Session 1 is STILL paused
    await second.handlers.get('session_shutdown')?.({ reason: 'resume' }, s2)
    const returned = installExtension()
    await runTurn(returned, s1, DEMO_B)
    expect(server.captured).toEqual([{ content: 'Session two prompt', session_id: 'session-persist-2' }])

    // Simulate /reload inside Session 1 -> Session 1 is STILL paused
    await returned.handlers.get('session_shutdown')?.({ reason: 'reload' }, s1)
    const reloaded = installExtension()
    await runTurn(reloaded, s1, 'Still paused after reload')
    expect(server.captured).toEqual([{ content: 'Session two prompt', session_id: 'session-persist-2' }])
  })

  it('keeps automatic capture inactive when globally disabled and explains why on status and resume', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-global-off', { notifications })

    await ext.commands.get('pc')?.('capture pause', ctx)
    await ext.commands.get('pc')?.('capture resume', ctx)
    await ext.commands.get('pc')?.('capture status', ctx)
    await runTurn(ext, ctx, DEMO_C)

    expect(server.captured).toEqual([])
    expect(notifications[1]?.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(notifications[2]?.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(notifications[2]?.message).toContain('Automatic prompt capture: disabled (global config)')
  })

  it('keeps /pc search and explicit save confirmation working while paused, and makes no requests when recall is also off', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release')
    const server = makeServerFetch()
    vi.stubGlobal('fetch', server.fetch)

    const ext = installExtension()
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const declinedCtx = makeContext('session-explicit', { notifications, confirm: async () => false })
    const approvedCtx = makeContext('session-explicit', { notifications, confirm: async () => true })

    await ext.commands.get('pc')?.('capture pause', approvedCtx)

    // /pc search still works
    await ext.commands.get('pc')?.('search release date', approvedCtx)
    expect(server.searches).toEqual(['release date'])
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: true })

    // /pc remember still requires confirmation: declined makes no write, approved writes
    await ext.commands.get('pc')?.('remember Release is Friday', declinedCtx)
    expect(server.remembers).toEqual([])
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: false, code: 'cancelled' })

    await ext.commands.get('pc')?.('remember Release is Friday', approvedCtx)
    expect(server.remembers).toEqual([{ kind: 'agent-note', text: 'Release is Friday' }])

    // pc_remember tool also preserves confirmation while paused
    const rememberTool = ext.tools.get('pc_remember')!
    const deniedTool = await rememberTool.execute(
      'call-1',
      { kind: 'decision', text: 'Tool note' },
      undefined,
      undefined,
      declinedCtx,
    )
    expect(deniedTool.details).toMatchObject({ ok: false, code: 'cancelled' })
    const allowedTool = await rememberTool.execute(
      'call-2',
      { kind: 'decision', text: 'Tool note' },
      undefined,
      undefined,
      approvedCtx,
    )
    expect(allowedTool.details).toMatchObject({ ok: true })
    expect(server.remembers).toHaveLength(2)

    // With prompt recall off and session paused, no HTTP calls are sent at all
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const quietFetch = vi.fn()
    vi.stubGlobal('fetch', quietFetch)
    const quietExt = installExtension()
    const quietCtx = makeContext('session-quiet')
    await quietExt.commands.get('pc')?.('capture pause', quietCtx)
    await runTurn(quietExt, quietCtx, DEMO_B)
    expect(quietFetch).not.toHaveBeenCalled()
  })
})
