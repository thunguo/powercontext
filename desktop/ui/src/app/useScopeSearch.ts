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

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionErrorCode } from "./connection-messages";
import { refreshConnectionState } from "./context";
import type { Language } from "./messages";
import { previewScopes } from "./preview-data";

export const SCOPE_SEARCH_DEBOUNCE_MS = 180;
export const SCOPE_SEARCH_MAX_LENGTH = 256;

type FetchMode = "initial" | "search" | "more" | "restart";

type SettledPage = {
  generation: number;
  query: string;
  items: ScopeDescriptor[];
  nextCursor: string | null;
};

type SearchError = {
  generation: number;
  query: string;
  cursor: string | null;
  reason: unknown;
};

export function appendScopes(
  previous: ScopeDescriptor[],
  next: ScopeDescriptor[],
): ScopeDescriptor[] {
  const seen = new Set(previous.map((scope) => scope.scope_id));
  const items = [...previous];
  for (const scope of next) {
    if (seen.has(scope.scope_id)) continue;
    seen.add(scope.scope_id);
    items.push(scope);
  }
  return items;
}

export type ScopeSearchState = {
  query: string;
  normalizedQuery: string;
  isSearching: boolean;
  items: ScopeDescriptor[];
  hasSettled: boolean;
  loading: boolean;
  paginationPending: boolean;
  error: unknown;
  permissionDenied: boolean;
  restartRequired: boolean;
  canLoadMore: boolean;
  canRetry: boolean;
  setQuery: (next: string) => void;
  clearQuery: () => void;
  loadMore: () => void;
  restart: () => void;
  retry: () => void;
};

type Options = {
  generation: number;
  open: boolean;
  canList: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
};

export function useScopeSearch({
  generation,
  open,
  canList,
  preview,
  language,
  onState,
}: Options): ScopeSearchState {
  const liveEnabled = canList && !preview;
  const [rawQuery, setRawQuery] = useState("");
  const [settled, setSettled] = useState<SettledPage | null>(null);
  const [pending, setPending] = useState<FetchMode | null>(null);
  const [errorState, setErrorState] = useState<SearchError | null>(null);

  const requestSeqRef = useRef(0);
  const generationRef = useRef(generation);
  const onStateRef = useRef(onState);
  const settledRef = useRef<SettledPage | null>(settled);
  const rawQueryRef = useRef(rawQuery);
  const timerRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(
    null,
  );
  const inFlightRef = useRef(false);

  generationRef.current = generation;
  onStateRef.current = onState;
  settledRef.current = settled;
  rawQueryRef.current = rawQuery;

  const clearDebounce = useCallback(() => {
    if (timerRef.current !== null) {
      globalThis.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const invalidatePending = useCallback(
    (cancelNative: boolean) => {
      clearDebounce();
      requestSeqRef.current += 1;
      if (inFlightRef.current) {
        inFlightRef.current = false;
        if (cancelNative) {
          void desktopApi.cancelScopes?.(generationRef.current)?.catch(() => {
            // Best-effort cancellation; stale responses are still ignored by seq/generation.
          });
        }
      }
    },
    [clearDebounce],
  );

  const dispatchFetch = useCallback(
    (
      targetGeneration: number,
      targetQuery: string,
      cursor: string | null,
      mode: FetchMode,
    ) => {
      clearDebounce();
      const seq = ++requestSeqRef.current;
      inFlightRef.current = true;
      setPending(mode);
      setErrorState(null);

      void desktopApi.scopes(targetGeneration, targetQuery, cursor).then(
        (next: ScopePage) => {
          if (
            requestSeqRef.current !== seq ||
            generationRef.current !== targetGeneration
          ) {
            return;
          }
          inFlightRef.current = false;
          setSettled((previous) => {
            const items =
              cursor &&
              previous &&
              previous.generation === targetGeneration &&
              previous.query === targetQuery
                ? appendScopes(previous.items, next.items)
                : appendScopes([], next.items);
            return {
              generation: targetGeneration,
              query: targetQuery,
              items,
              nextCursor: next.next_cursor ?? null,
            };
          });
          setPending(null);
          setErrorState(null);
        },
        (reason: unknown) => {
          const sameConnection = generationRef.current === targetGeneration;
          if (sameConnection && onStateRef.current) {
            void refreshConnectionState(onStateRef.current);
          }
          if (requestSeqRef.current !== seq || !sameConnection) {
            return;
          }
          inFlightRef.current = false;
          setPending(null);
          setErrorState({
            generation: targetGeneration,
            query: targetQuery,
            cursor,
            reason,
          });
        },
      );
    },
    [clearDebounce],
  );

  useEffect(() => {
    if (!open) {
      invalidatePending(true);
      setRawQuery("");
      setSettled(null);
      setPending(null);
      setErrorState(null);
      return;
    }
    if (!liveEnabled) {
      invalidatePending(false);
      setSettled(null);
      setPending(null);
      setErrorState(null);
      return;
    }
    setRawQuery("");
    setSettled(null);
    setErrorState(null);
    dispatchFetch(generation, "", null, "initial");
    return () => {
      invalidatePending(true);
    };
  }, [dispatchFetch, generation, invalidatePending, liveEnabled, open]);

  const setQuery = useCallback(
    (nextRaw: string) => {
      const clamped = nextRaw.slice(0, SCOPE_SEARCH_MAX_LENGTH);
      const prevNormalized = rawQueryRef.current.trim();
      const nextNormalized = clamped.trim();
      setRawQuery(clamped);

      if (!liveEnabled || !open) return;
      if (nextNormalized === prevNormalized) return;

      const currentSettled = settledRef.current;
      const canReuseSettled =
        currentSettled !== null &&
        currentSettled.generation === generationRef.current &&
        currentSettled.query === nextNormalized;

      invalidatePending(canReuseSettled);
      setErrorState(null);

      if (canReuseSettled) {
        setPending(null);
        return;
      }

      setPending("search");
      const targetGeneration = generationRef.current;
      timerRef.current = globalThis.setTimeout(() => {
        timerRef.current = null;
        if (generationRef.current !== targetGeneration) return;
        dispatchFetch(targetGeneration, nextNormalized, null, "search");
      }, SCOPE_SEARCH_DEBOUNCE_MS);
    },
    [dispatchFetch, invalidatePending, liveEnabled, open],
  );

  const clearQuery = useCallback(() => {
    const prevNormalized = rawQueryRef.current.trim();
    setRawQuery("");
    if (!liveEnabled || !open) return;
    if (prevNormalized === "" && settledRef.current?.query === "") {
      return;
    }
    invalidatePending(false);
    setErrorState(null);
    dispatchFetch(generationRef.current, "", null, "search");
  }, [dispatchFetch, invalidatePending, liveEnabled, open]);

  const normalizedQuery = rawQuery.trim();
  const isSearching = normalizedQuery.length > 0;

  const currentSettled =
    settled &&
    settled.generation === generation &&
    settled.query === normalizedQuery
      ? settled
      : null;

  const currentError =
    errorState &&
    errorState.generation === generation &&
    errorState.query === normalizedQuery
      ? errorState
      : null;

  const previewItems = useMemo(() => {
    if (!preview) return [];
    const all = previewScopes(language);
    if (!normalizedQuery) return all;
    const needle = normalizedQuery.toLocaleLowerCase();
    return all.filter((scope) =>
      scope.title.toLocaleLowerCase().includes(needle),
    );
  }, [language, normalizedQuery, preview]);

  const items = preview ? previewItems : (currentSettled?.items ?? []);
  const hasSettled = preview || currentSettled !== null;
  const error = preview ? null : (currentError?.reason ?? null);
  const errorCode = connectionErrorCode(error);
  const permissionDenied = errorCode === "forbidden";
  const cursorExpired = errorCode === "cursor_expired";
  const paginationPending = pending === "more" || pending === "restart";
  const loading =
    liveEnabled && (pending === "initial" || pending === "search");

  // Keep page-one recovery available if restarting after an expired cursor also fails.
  const restartRequired =
    !preview &&
    (cursorExpired ||
      pending === "restart" ||
      (currentError !== null &&
        currentError.cursor === null &&
        currentSettled !== null &&
        !permissionDenied));

  const canLoadMore =
    liveEnabled &&
    !restartRequired &&
    !permissionDenied &&
    Boolean(currentSettled?.nextCursor);

  const canRetry =
    liveEnabled &&
    currentError !== null &&
    !permissionDenied &&
    !restartRequired &&
    !canLoadMore;

  const loadMore = useCallback(() => {
    if (!liveEnabled || !open || pending !== null) return;
    const cursor = currentSettled?.nextCursor;
    if (!cursor) return;
    dispatchFetch(generationRef.current, normalizedQuery, cursor, "more");
  }, [
    currentSettled?.nextCursor,
    dispatchFetch,
    liveEnabled,
    normalizedQuery,
    open,
    pending,
  ]);

  const restart = useCallback(() => {
    if (!liveEnabled || !open || pending !== null) return;
    dispatchFetch(generationRef.current, normalizedQuery, null, "restart");
  }, [dispatchFetch, liveEnabled, normalizedQuery, open, pending]);

  const retry = useCallback(() => {
    if (!liveEnabled || !open || pending !== null || !currentError) return;
    const retryCursor =
      currentError.cursor !== null &&
      connectionErrorCode(currentError.reason) !== "cursor_expired"
        ? currentError.cursor
        : null;
    dispatchFetch(
      generationRef.current,
      normalizedQuery,
      retryCursor,
      retryCursor !== null ? "more" : currentSettled ? "restart" : "search",
    );
  }, [
    currentError,
    currentSettled,
    dispatchFetch,
    liveEnabled,
    normalizedQuery,
    open,
    pending,
  ]);

  return {
    query: rawQuery,
    normalizedQuery,
    isSearching,
    items,
    hasSettled,
    loading,
    paginationPending,
    error,
    permissionDenied,
    restartRequired,
    canLoadMore,
    canRetry,
    setQuery,
    clearQuery,
    loadMore,
    restart,
    retry,
  };
}
