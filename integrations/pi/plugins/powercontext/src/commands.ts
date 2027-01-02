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

import { createSessionCaptureController, type CaptureControl } from './capture-state.ts'
import { memoryProtocolCheck, memoryProtocolRecovery } from './memory-compatibility.ts'
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent'
import {
  confirmDurableWrite,
  invokeOperation,
  invokeScopedOperation,
  unavailableResult,
  type ToolResult,
} from './invoke.ts'
import type { PluginRuntime } from './recall.ts'

type CommandContext = {
  cwd: string
  hasUI: boolean
  signal?: AbortSignal
  sessionManager?: {
    getSessionId?: () => string
  }
  ui: {
    confirm: (title: string, message: string) => Promise<boolean>
    notify: (message: string, level: 'info' | 'error') => void
  }
}

const CAPTURE_USAGE = 'Usage: /pc capture <pause|resume|status>'
const CAPTURE_SCOPE_NOTE =
  'Scope: current Pi session in this running plugin process only. Controls only the Pi plugin\'s automatic capture of ' +
  'user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and ' +
  'independent Gateway capture follow their own settings.'

const fallbackCaptureControls = new WeakMap<PluginRuntime, CaptureControl>()

function captureControlFor(runtime: PluginRuntime): CaptureControl {
  if (runtime.captureControl) return runtime.captureControl
  let fallback = fallbackCaptureControls.get(runtime)
  if (!fallback) {
    fallback = createSessionCaptureController(new Set<string>())
    fallbackCaptureControls.set(runtime, fallback)
  }
  return fallback
}

function captureStatusSummary(configured: boolean, paused: boolean): string {
  if (!configured) {
    return paused
      ? 'disabled (global: POWERCONTEXT_PI_CAPTURE_PROMPTS=false; session pause set)'
      : 'disabled (global: POWERCONTEXT_PI_CAPTURE_PROMPTS=false)'
  }
  return paused ? 'paused (this session)' : 'active'
}

function formatCaptureCommandOutput(
  action: 'pause' | 'resume' | 'status',
  configured: boolean,
  paused: boolean,
  changed: boolean,
): string {
  if (action === 'pause') {
    const headline = !configured
      ? (changed
        ? 'Automatic prompt capture paused for this session (automatic capture is also disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false; no automatic writes occur).'
        : 'Automatic prompt capture is already paused for this session (and disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false; no automatic writes occur).')
      : (changed
        ? 'Automatic prompt capture paused for this session.'
        : 'Automatic prompt capture is already paused for this session.')
    return `${headline}\n${CAPTURE_SCOPE_NOTE}`
  }
  if (action === 'resume') {
    const headline = !configured
      ? (changed
        ? 'Session capture pause cleared, but automatic prompt capture remains inactive because it is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false. Resuming does not enable automatic writes.'
        : 'Session capture is not paused, but automatic prompt capture remains inactive because it is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false. Resuming does not enable automatic writes.')
      : (changed
        ? 'Automatic prompt capture resumed for this session. Inputs submitted while paused will not be backfilled.'
        : 'Automatic prompt capture is already active for this session.')
    return `${headline}\n${CAPTURE_SCOPE_NOTE}`
  }
  if (!configured) {
    return [
      'Automatic prompt capture: disabled (global config)',
      `Session pause: ${paused ? 'paused' : 'not paused'}`,
      'Effective capture: inactive — automatic capture is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false, so no automatic writes occur even when resumed.',
      CAPTURE_SCOPE_NOTE,
    ].join('\n')
  }
  if (paused) {
    return [
      'Automatic prompt capture: paused (this session)',
      'Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)',
      'Effective capture: inactive — inputs submitted while paused are skipped and will not be backfilled after resume.',
      CAPTURE_SCOPE_NOTE,
    ].join('\n')
  }
  return [
    'Automatic prompt capture: active',
    'Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)',
    'Effective capture: active — eligible user prompts are captured as Sources.',
    CAPTURE_SCOPE_NOTE,
  ].join('\n')
}

function handleCaptureCommand(tokens: string[], runtime: PluginRuntime, context: CommandContext): void {
  const action = tokens[1]
  if (tokens.length !== 2 || (action !== 'pause' && action !== 'resume' && action !== 'status')) {
    report(context, CAPTURE_USAGE, true)
    return
  }
  const control = captureControlFor(runtime)
  const sessionId = context.sessionManager?.getSessionId?.()
  const configured = runtime.config.capturePrompts
  if (action === 'pause') {
    const result = control.pause(sessionId)
    report(context, formatCaptureCommandOutput('pause', configured, result.paused, result.changed))
    return
  }
  if (action === 'resume') {
    const result = control.resume(sessionId)
    report(context, formatCaptureCommandOutput('resume', configured, result.paused, result.changed))
    return
  }
  const paused = control.isPaused(sessionId)
  report(context, formatCaptureCommandOutput('status', configured, paused, false))
}

function format(result: ToolResult | Record<string, unknown>): string {
  return JSON.stringify(result, null, 2)
}

function report(context: CommandContext, message: string, isError = false): void {
  if (context.hasUI) {
    context.ui.notify(message, isError ? 'error' : 'info')
    return
  }
  console.log(message)
}

async function handleRemember(runtime: PluginRuntime, context: CommandContext, text: string): Promise<ToolResult> {
  if (!text) return { ok: false, code: 'invalid_request', message: 'Usage: /pc remember <text>' }
  const confirmation = await confirmDurableWrite(context, 'remember operation')
  if (confirmation) return confirmation
  return invokeScopedOperation(runtime, context, 'remember_memory', { kind: 'agent-note', text })
}

export async function handlePcCommand(
  rawInput: string,
  runtime: PluginRuntime,
  context: CommandContext,
): Promise<void> {
  const tokens = rawInput.trim().split(/\s+/).filter(Boolean)
  const command = tokens[0]
  if (!command) {
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      const paused = captureControlFor(runtime).isPaused(context.sessionManager?.getSessionId?.())
      const captureLine = captureStatusSummary(runtime.config.capturePrompts, paused)
      report(
        context,
        `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\ncapture=${captureLine}\n` +
        'Use /pc doctor to check Server readiness, or /pc capture <pause|resume|status> to control automatic prompt capture in this session.',
      )
    } catch {
      report(context, format(unavailableResult()), true)
    }
    return
  }
  if (command === 'capture') {
    handleCaptureCommand(tokens, runtime, context)
    return
  }
  if (command === 'doctor') {
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      const [live, ready] = await Promise.all([
        invokeOperation(runtime.client, 'get_liveness', {}, scopeId, context.signal),
        invokeOperation(runtime.client, 'get_readiness', {}, scopeId, context.signal),
      ])
      const info = await invokeOperation(runtime.client, 'get_server_info', {}, scopeId, context.signal)
      const memory = info.ok ? memoryProtocolCheck((info.data as { feature_contracts?: unknown })?.feature_contracts, 'server-info', 'pi')
        : { ...info, recovery: 'Memory compatibility is unverified. Check the discovery endpoint and its permissions. ' + memoryProtocolRecovery('pi') }
      const ok = live.ok && ready.ok && memory.ok
      report(context, format({ ok, live, ready, memory }), !ok)
    } catch {
      report(context, format(unavailableResult()), true)
    }
    return
  }
  if (command === 'search') {
    const query = tokens.slice(1).join(' ')
    const result = query
      ? await invokeScopedOperation(runtime, context, 'search_memory', { query, limit: 8, mode: 'auto' })
      : { ok: false, code: 'invalid_request', message: 'Usage: /pc search <query>' }
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'remember') {
    const result = await handleRemember(runtime, context, tokens.slice(1).join(' '))
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'flush') {
    const confirmation = await confirmDurableWrite(context, 'flush operation')
    const result = confirmation ?? await invokeScopedOperation(runtime, context, 'flush_memory', {})
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'stats') {
    const result = await invokeScopedOperation(runtime, context, 'get_stats', {})
    report(context, format(result), !result.ok)
    return
  }
  report(
    context,
    'Unknown /pc subcommand. Try doctor, search, remember, flush, stats, or capture <pause|resume|status>.',
    true,
  )
}

export function registerCommands(pi: ExtensionAPI, runtime: PluginRuntime): void {
  pi.registerCommand('pc', {
    description: 'PowerContext status, search, capture control, and diagnostics',
    handler: async (args, context) => {
      await handlePcCommand(args, runtime, context)
    },
  })
}
