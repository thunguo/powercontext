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

const PAUSED_SESSIONS_KEY = Symbol.for('powercontext.pi.pausedCaptureSessions.v1')
const MAX_PENDING_INPUTS = 64

export interface CaptureToggleResult {
  paused: boolean
  changed: boolean
}

export interface CaptureControl {
  isPaused: (sessionId?: string) => boolean
  pause: (sessionId?: string) => CaptureToggleResult
  resume: (sessionId?: string) => CaptureToggleResult
}

export interface SessionCaptureController extends CaptureControl {
  recordInput: (sessionId: string | undefined, rawText: string, captureConfigured: boolean, isStreaming: boolean) => void
  beginCompaction: (sessionId: string | undefined, reason?: string, signal?: AbortSignal) => void
  endCompaction: (sessionId: string | undefined, reason?: string) => void
  resolveTurnCapture: (sessionId: string | undefined, prompt: string, captureConfigured: boolean) => boolean
  endAgentTurn: (sessionId: string | undefined) => void
  clearSessionPending: (sessionId: string | undefined) => void
}

interface PendingInput {
  id: number
  text: string
  captureAllowed: boolean
  inCompaction: boolean
}

interface SessionPendingState {
  pending: PendingInput[]
  activeCompactions: number
  nextId: number
}

export function normalizeSessionId(value: string | undefined): string {
  const trimmed = typeof value === 'string' ? value.trim() : ''
  return trimmed || 'unknown'
}

/**
 * Process-wide set of Pi session IDs with automatic capture paused.
 * Stored on globalThis via Symbol.for so pause state stays local to the running
 * Pi process while surviving /reload and switching away from and back to a session.
 */
export function getProcessPausedCaptureSessions(): Set<string> {
  const holder = globalThis as Record<symbol, unknown>
  const existing = holder[PAUSED_SESSIONS_KEY]
  if (existing instanceof Set) return existing as Set<string>
  const created = new Set<string>()
  holder[PAUSED_SESSIONS_KEY] = created
  return created
}

export function createSessionCaptureController(
  pausedSessions: Set<string> = getProcessPausedCaptureSessions(),
): SessionCaptureController {
  const pendingBySession = new Map<string, SessionPendingState>()

  function getPendingState(sessionId: string): SessionPendingState {
    let state = pendingBySession.get(sessionId)
    if (!state) {
      state = { pending: [], activeCompactions: 0, nextId: 0 }
      pendingBySession.set(sessionId, state)
    }
    return state
  }

  function removeById(state: SessionPendingState, id: number): void {
    const index = state.pending.findIndex((entry) => entry.id === id)
    if (index >= 0) state.pending.splice(index, 1)
  }

  function consumeEntry(state: SessionPendingState, entry: PendingInput): void {
    removeById(state, entry.id)
    if (!state.pending.some((item) => item.inCompaction)) {
      state.activeCompactions = 0
    }
  }

  function isPaused(rawSessionId?: string): boolean {
    return pausedSessions.has(normalizeSessionId(rawSessionId))
  }

  function pause(rawSessionId?: string): CaptureToggleResult {
    const sessionId = normalizeSessionId(rawSessionId)
    const changed = !pausedSessions.has(sessionId)
    pausedSessions.add(sessionId)
    return { paused: true, changed }
  }

  function resume(rawSessionId?: string): CaptureToggleResult {
    const sessionId = normalizeSessionId(rawSessionId)
    const changed = pausedSessions.delete(sessionId)
    return { paused: false, changed }
  }

  function recordInput(
    rawSessionId: string | undefined,
    rawText: string,
    captureConfigured: boolean,
    isStreaming: boolean,
  ): void {
    // Steer and follow-up inputs queued while streaming do not trigger before_agent_start.
    if (isStreaming) return
    const sessionId = normalizeSessionId(rawSessionId)
    const state = getPendingState(sessionId)
    const captureAllowed = captureConfigured && !pausedSessions.has(sessionId)
    state.nextId += 1
    state.pending.push({
      id: state.nextId,
      text: rawText.trim(),
      captureAllowed,
      inCompaction: false,
    })
    if (state.pending.length > MAX_PENDING_INPUTS) {
      state.pending.splice(0, state.pending.length - MAX_PENDING_INPUTS)
    }
  }

  function beginCompaction(rawSessionId: string | undefined, reason?: string, signal?: AbortSignal): void {
    if (reason === 'manual') return
    const sessionId = normalizeSessionId(rawSessionId)
    const state = pendingBySession.get(sessionId)
    if (!state || state.pending.length === 0) return
    state.activeCompactions += 1
    for (const entry of state.pending) {
      entry.inCompaction = true
    }
    if (signal && !signal.aborted) {
      signal.addEventListener('abort', () => endCompaction(sessionId, reason), { once: true })
    }
  }

  function endCompaction(rawSessionId: string | undefined, reason?: string): void {
    if (reason === 'manual') return
    const sessionId = normalizeSessionId(rawSessionId)
    const state = pendingBySession.get(sessionId)
    if (!state || state.activeCompactions === 0) return
    state.activeCompactions -= 1
  }

  function resolveTurnCapture(
    rawSessionId: string | undefined,
    prompt: string,
    captureConfigured: boolean,
  ): boolean {
    const sessionId = normalizeSessionId(rawSessionId)
    const trimmed = prompt.trim()
    const state = pendingBySession.get(sessionId)

    if (!captureConfigured) {
      if (state && state.pending.length > 0) {
        const match = state.pending.find((entry) => entry.text === trimmed)
        if (match) consumeEntry(state, match)
        else if (state.pending.length === 1) consumeEntry(state, state.pending[0]!)
      }
      return false
    }

    if (!state || state.pending.length === 0) {
      return !pausedSessions.has(sessionId)
    }

    const pausedInCompaction = state.pending.filter((entry) => entry.inCompaction && !entry.captureAllowed)
    const matches = state.pending.filter((entry) => entry.text === trimmed)

    if (matches.length > 0) {
      const pausedCompactedMatch = matches.find((entry) => entry.inCompaction && !entry.captureAllowed)
      if (pausedCompactedMatch) {
        consumeEntry(state, pausedCompactedMatch)
        return false
      }

      const latestMatch = matches[matches.length - 1]!
      if (!latestMatch.captureAllowed) {
        for (const match of matches) {
          if (match.id === latestMatch.id || !match.inCompaction) {
            consumeEntry(state, match)
          }
        }
        return false
      }

      // Fail closed if an earlier paused prompt entered pre-prompt compaction and has not
      // yet resolved: Pi does not expose a turn token connecting input to before_agent_start,
      // so an expanded or transformed paused prompt could collide with a handled input or
      // an overlapping prompt started out of order.
      const earlierPausedInCompaction = pausedInCompaction.find((entry) => entry.id < latestMatch.id)
      if (earlierPausedInCompaction) {
        consumeEntry(state, latestMatch)
        if (state.activeCompactions === 0) {
          consumeEntry(state, earlierPausedInCompaction)
        }
        return false
      }

      for (const match of matches) {
        if (match.id === latestMatch.id || !match.inCompaction) {
          consumeEntry(state, match)
        }
      }
      return true
    }

    // No exact text match: prompt template/skill expansion or another extension rewrote the input.
    if (pausedInCompaction.length > 0) {
      if (state.activeCompactions === 0) {
        consumeEntry(state, pausedInCompaction[0]!)
      }
      return false
    }

    if (state.pending.length === 1) {
      const only = state.pending[0]!
      consumeEntry(state, only)
      return only.captureAllowed
    }

    const pausedEntry = state.pending.find((entry) => !entry.captureAllowed)
    if (pausedEntry || pausedSessions.has(sessionId)) {
      if (pausedEntry && state.activeCompactions === 0) {
        consumeEntry(state, pausedEntry)
      }
      return false
    }

    consumeEntry(state, state.pending[0]!)
    return true
  }

  function endAgentTurn(rawSessionId: string | undefined): void {
    const sessionId = normalizeSessionId(rawSessionId)
    const state = pendingBySession.get(sessionId)
    if (!state) return
    if (state.activeCompactions === 0 && !state.pending.some((entry) => entry.inCompaction)) {
      pendingBySession.delete(sessionId)
    }
  }

  function clearSessionPending(rawSessionId: string | undefined): void {
    pendingBySession.delete(normalizeSessionId(rawSessionId))
  }

  return {
    isPaused,
    pause,
    resume,
    recordInput,
    beginCompaction,
    endCompaction,
    resolveTurnCapture,
    endAgentTurn,
    clearSessionPending,
  }
}
