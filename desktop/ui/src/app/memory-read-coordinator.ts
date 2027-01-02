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

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type RefObject,
} from "react";
import type {
  ArtifactReference,
  AtomicMemoryDetail,
  AtomicMemoryState,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionErrorCode } from "./connection-messages";

export type NativeMemoryItem = {
  id: string;
  text: string;
  reference: ArtifactReference;
  state: AtomicMemoryState;
};

export type SearchReadState = {
  term: string;
  items: NativeMemoryItem[];
  error?: unknown;
};

export type DetailReadState =
  | { id: string; entry: AtomicMemoryDetail }
  | { id: string; error: unknown };

export type ReadPhase = "idle" | "scheduled" | "loading" | "retrying";
export type ReadMode = "initial" | "retry";

type ChannelSlot = {
  token: symbol | null;
  phase: ReadPhase;
  timer: number | null;
  restoreFocus: boolean;
};

const RETRYABLE_MEMORY_READ_ERRORS = new Set([
  "network",
  "timeout",
  "server",
  "busy",
  "authentication_unavailable",
  "runtime_not_ready",
]);

export function isRetryableMemoryReadError(error: unknown): boolean {
  const code = connectionErrorCode(error);
  return !!code && RETRYABLE_MEMORY_READ_ERRORS.has(code);
}

export function nativeMemoryItem(
  reference: ArtifactReference,
  text: string,
  state: AtomicMemoryState,
): NativeMemoryItem {
  return {
    id: JSON.stringify([
      reference.family,
      reference.artifact_id,
      reference.revision,
    ]),
    text,
    reference,
    state,
  };
}

function createChannelSlot(): ChannelSlot {
  return {
    token: null,
    phase: "idle",
    timer: null,
    restoreFocus: false,
  };
}

function clearSlot(slot: ChannelSlot) {
  if (slot.timer !== null) {
    window.clearTimeout(slot.timer);
    slot.timer = null;
  }
  slot.token = null;
  slot.phase = "idle";
  slot.restoreFocus = false;
}

function restoreRetryFocus(
  slot: ChannelSlot,
  button: HTMLButtonElement | null,
) {
  if (!slot.restoreFocus || !button || button.disabled) return;
  slot.restoreFocus = false;
  if (
    document.activeElement === document.body ||
    document.activeElement === null
  ) {
    button.focus({ preventScroll: true });
  }
}

type CoordinatorOptions = {
  contextKey: string;
  readAccessVersionRef: RefObject<number>;
  searchTermRef: RefObject<string>;
  onSearchRecovered: () => void;
  onReadFailure: (error: unknown, current: boolean) => boolean;
  onDetailAccessError: (error: unknown) => void;
  onContextReset: () => void;
};

/**
 * Coordinates Memory keyword searches and exact-revision detail reads behind
 * one request lifecycle:
 * - Initial reads and manual retries execute through the same request runner
 *   and stale-response guard (`token`, `contextKey`, `readAccessVersion`).
 * - Rapid retry activations are deduplicated synchronously per channel.
 * - Search and detail retries are mutually exclusive while the other channel
 *   has an active or pending read (both share native `memory_reads`), and an
 *   already-running detail retry completes cleanly before a pending search
 *   refresh proceeds.
 */
export function useMemoryReadCoordinator({
  contextKey,
  readAccessVersionRef,
  searchTermRef,
  onSearchRecovered,
  onReadFailure,
  onDetailAccessError,
  onContextReset,
}: CoordinatorOptions) {
  const [search, setSearch] = useState<SearchReadState>();
  const [detail, setDetail] = useState<DetailReadState>();
  const [searchPhase, setSearchPhase] = useState<ReadPhase>("idle");
  const [detailPhase, setDetailPhase] = useState<ReadPhase>("idle");
  const [searchRefreshPending, setSearchRefreshPending] = useState(false);
  const [searchRefreshTick, setSearchRefreshTick] = useState(0);

  const mountedRef = useRef(true);
  const contextKeyRef = useRef(contextKey);
  const searchSlotRef = useRef<ChannelSlot>(createChannelSlot());
  const detailSlotRef = useRef<ChannelSlot>(createChannelSlot());
  const pendingSearchRefreshRef = useRef(false);
  const searchRetryButtonRef = useRef<HTMLButtonElement>(null);
  const detailRetryButtonRef = useRef<HTMLButtonElement>(null);

  const callbacksRef = useRef({
    onSearchRecovered,
    onReadFailure,
    onDetailAccessError,
    onContextReset,
  });
  useLayoutEffect(() => {
    callbacksRef.current = {
      onSearchRecovered,
      onReadFailure,
      onDetailAccessError,
      onContextReset,
    };
  });

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearSlot(searchSlotRef.current);
      clearSlot(detailSlotRef.current);
      pendingSearchRefreshRef.current = false;
    };
  }, []);

  const setPendingSearchRefresh = useCallback((pending: boolean) => {
    pendingSearchRefreshRef.current = pending;
    setSearchRefreshPending(pending);
  }, []);

  const flushDeferredSearchRefresh = useCallback(() => {
    if (!pendingSearchRefreshRef.current) return;
    if (detailSlotRef.current.phase === "retrying") return;
    if (!searchTermRef.current) {
      setPendingSearchRefresh(false);
      return;
    }
    setSearchRefreshTick((tick) => tick + 1);
  }, [searchTermRef, setPendingSearchRefresh]);

  const cancelChannel = useCallback(
    (
      channel: "search" | "detail",
      options?: { clearPendingRefresh?: boolean },
    ) => {
      if (channel === "search") {
        clearSlot(searchSlotRef.current);
        setSearchPhase("idle");
        if (options?.clearPendingRefresh) setPendingSearchRefresh(false);
        return;
      }
      const wasRetrying = detailSlotRef.current.phase === "retrying";
      clearSlot(detailSlotRef.current);
      setDetailPhase("idle");
      if (wasRetrying) flushDeferredSearchRefresh();
    },
    [flushDeferredSearchRefresh, setPendingSearchRefresh],
  );

  const runChannel = useCallback(
    <T>({
      channel,
      mode,
      delayMs = 0,
      request,
      onSuccess,
      onError,
    }: {
      channel: "search" | "detail";
      mode: ReadMode;
      delayMs?: number;
      request: () => Promise<T>;
      onSuccess: (result: T) => void;
      onError: (error: unknown, isLatest: boolean) => void;
    }) => {
      const slot =
        channel === "search" ? searchSlotRef.current : detailSlotRef.current;
      const setPhase = channel === "search" ? setSearchPhase : setDetailPhase;

      if (mode === "retry") {
        if (slot.phase !== "idle") return false;
        if (
          channel === "detail" &&
          (searchSlotRef.current.phase !== "idle" ||
            pendingSearchRefreshRef.current)
        ) {
          return false;
        }
        if (
          channel === "search" &&
          (detailSlotRef.current.phase !== "idle" ||
            pendingSearchRefreshRef.current)
        ) {
          return false;
        }
      }

      clearSlot(slot);
      const token = Symbol(channel);
      const requestContext = contextKeyRef.current;
      const activePhase: ReadPhase =
        mode === "retry" ? "retrying" : delayMs > 0 ? "scheduled" : "loading";
      slot.token = token;
      slot.phase = activePhase;
      slot.restoreFocus = mode === "retry";
      setPhase(activePhase);

      if (channel === "search" && pendingSearchRefreshRef.current) {
        setPendingSearchRefresh(false);
      }

      const dispatch = () => {
        if (!mountedRef.current || slot.token !== token) return;
        const access = readAccessVersionRef.current;
        if (slot.phase === "scheduled") {
          slot.phase = "loading";
          setPhase("loading");
        }
        void request().then(
          (result) => {
            if (
              !mountedRef.current ||
              requestContext !== contextKeyRef.current
            ) {
              return;
            }
            const isLatest = slot.token === token;
            if (!isLatest) return;
            slot.token = null;
            slot.phase = "idle";
            slot.restoreFocus = false;
            setPhase("idle");
            if (access === readAccessVersionRef.current) {
              onSuccess(result);
            }
            if (channel === "detail") flushDeferredSearchRefresh();
          },
          (error: unknown) => {
            if (
              !mountedRef.current ||
              requestContext !== contextKeyRef.current
            ) {
              return;
            }
            const isLatest = slot.token === token;
            if (isLatest) {
              slot.token = null;
              slot.phase = "idle";
              setPhase("idle");
            }
            if (access === readAccessVersionRef.current) {
              onError(error, isLatest);
            }
            if (channel === "detail" && isLatest) {
              flushDeferredSearchRefresh();
            }
          },
        );
      };

      if (delayMs > 0) {
        slot.timer = window.setTimeout(() => {
          slot.timer = null;
          dispatch();
        }, delayMs);
      } else {
        dispatch();
      }
      return true;
    },
    [flushDeferredSearchRefresh, readAccessVersionRef, setPendingSearchRefresh],
  );

  const startSearch = useCallback(
    ({
      generation,
      term,
      mode,
      delayMs = 0,
    }: {
      generation: number;
      term: string;
      mode: ReadMode;
      delayMs?: number;
    }) =>
      runChannel({
        channel: "search",
        mode,
        delayMs,
        request: () => desktopApi.search(generation, term),
        onSuccess: ({ hits }) => {
          callbacksRef.current.onSearchRecovered();
          setSearch({
            term,
            items: hits.map((hit) =>
              nativeMemoryItem(hit.artifact, hit.text, "active"),
            ),
          });
        },
        onError: (error, isLatest) => {
          callbacksRef.current.onReadFailure(error, isLatest);
          if (isLatest) setSearch({ term, items: [], error });
        },
      }),
    [runChannel],
  );

  const startDetail = useCallback(
    ({
      generation,
      itemId,
      reference,
      mode,
    }: {
      generation: number;
      itemId: string;
      reference: ArtifactReference;
      mode: ReadMode;
    }) =>
      runChannel({
        channel: "detail",
        mode,
        request: () => desktopApi.atomicEntry(generation, reference),
        onSuccess: (entry) => {
          setDetail({ id: itemId, entry });
        },
        onError: (error, isLatest) => {
          if (isLatest) setDetail({ id: itemId, error });
          if (
            callbacksRef.current.onReadFailure(error, isLatest) &&
            (isLatest || !searchTermRef.current)
          ) {
            callbacksRef.current.onDetailAccessError(error);
          }
        },
      }),
    [runChannel, searchTermRef],
  );

  const scheduleSearchRefresh = useCallback(() => {
    // Invalidate any in-flight search immediately so a stale response racing
    // React effect cleanup cannot overwrite fresh post-mutation state.
    cancelChannel("search", { clearPendingRefresh: false });
    if (!searchTermRef.current) {
      setPendingSearchRefresh(false);
      return;
    }
    setPendingSearchRefresh(true);
    if (detailSlotRef.current.phase !== "retrying") {
      setSearchRefreshTick((tick) => tick + 1);
    }
  }, [cancelChannel, searchTermRef, setPendingSearchRefresh]);

  const cancelSearch = useCallback(
    () => cancelChannel("search", { clearPendingRefresh: true }),
    [cancelChannel],
  );

  const cancelDetail = useCallback(
    () => cancelChannel("detail"),
    [cancelChannel],
  );

  const resetAll = useCallback(() => {
    clearSlot(searchSlotRef.current);
    clearSlot(detailSlotRef.current);
    setSearchPhase("idle");
    setDetailPhase("idle");
    setPendingSearchRefresh(false);
    setSearch(undefined);
    setDetail(undefined);
  }, [setPendingSearchRefresh]);

  useLayoutEffect(() => {
    if (contextKeyRef.current === contextKey) return;
    contextKeyRef.current = contextKey;
    resetAll();
    callbacksRef.current.onContextReset();
  }, [contextKey, resetAll]);

  const searchRetrying = searchPhase === "retrying";
  const detailRetrying = detailPhase === "retrying";
  const searchRetryBlocked =
    detailPhase !== "idle" ||
    searchRefreshPending ||
    searchPhase === "scheduled" ||
    searchPhase === "loading";
  const detailRetryBlocked = searchPhase !== "idle" || searchRefreshPending;

  useEffect(() => {
    if (!searchRetrying && !searchRetryBlocked) {
      restoreRetryFocus(searchSlotRef.current, searchRetryButtonRef.current);
    }
  }, [search, searchRetrying, searchRetryBlocked]);

  useEffect(() => {
    if (!detailRetrying && !detailRetryBlocked) {
      restoreRetryFocus(detailSlotRef.current, detailRetryButtonRef.current);
    }
  }, [detail, detailRetrying, detailRetryBlocked]);

  return {
    search,
    setSearch,
    detail,
    setDetail,
    searchRetrying,
    detailRetrying,
    searchRetryBlocked,
    detailRetryBlocked,
    searchRefreshTick,
    searchRetryButtonRef,
    detailRetryButtonRef,
    startSearch,
    startDetail,
    scheduleSearchRefresh,
    cancelSearch,
    cancelDetail,
    resetAll,
  };
}
