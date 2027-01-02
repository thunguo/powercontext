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

import { afterEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "../src/app/App";
import { TopBar } from "../src/app/TopBar";
import type {
  AtomicMemoryRecord,
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    setMenuLanguage: vi.fn(async () => undefined),
    observeRuntimeLiveness: vi.fn(async () => ({
      value: { status: "ok" },
      error: null,
      checkedAt: Date.now(),
    })),
    observeRuntimeCapabilities: vi.fn(async () => ({
      value: null,
      error: null,
      checkedAt: Date.now(),
    })),
    probeRuntimeReadiness: vi.fn(async () => ({
      value: null,
      error: null,
      checkedAt: Date.now(),
    })),
    cancelRuntime: vi.fn(async () => undefined),
    stats: vi.fn(async () => {
      throw { code: "not_found" };
    }),
    cancelStats: vi.fn(async () => undefined),
    sessionSummary: vi.fn(async () => ({
      startedAt: 0,
      operations: [],
      recentFailures: [],
      degraded: [],
    })),
    resetSessionObservations: vi.fn(async () => undefined),
    previewSessionDiagnostics: vi.fn(async () => ""),
    remember: vi.fn(),
    listMemories: vi.fn(async () => ({ items: [], next_cursor: null })),
    search: vi.fn(async () => ({ hits: [] })),
    atomicEntry: vi.fn(),
    atomicMemoryState: vi.fn(),
    replaceAtomicMemory: vi.fn(),
    forgetAtomicMemory: vi.fn(),
    cancelMemory: vi.fn(async () => undefined),
    state: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    check: vi.fn(),
    retryConnection: vi.fn(),
    probeReadiness: vi.fn(),
    disconnect: vi.fn(),
    invalidate: vi.fn(),
    scopes: vi.fn(),
    defaultScope: vi.fn(),
    cancelScopes: vi.fn(async () => undefined),
    selectScope: vi.fn(),
    createScope: vi.fn(),
    updateScope: vi.fn(),
  },
}));

function makeScope(scopeId: string, title: string): ScopeDescriptor {
  return {
    scope_id: scopeId,
    title,
    summary: `${title} summary`,
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
}

function makeConnectedState(options?: {
  generation?: number;
  activeScope?: ScopeDescriptor | null;
  supportedOperations?: string[];
  connectionId?: string;
  connectionName?: string;
}): DesktopState {
  const generation = options?.generation ?? 1;
  const connectionId = options?.connectionId ?? "conn-1";
  const connectionName = options?.connectionName ?? "Local Server";
  const activeScope =
    options?.activeScope === undefined
      ? makeScope("scope-000-default", "Default Workspace")
      : options.activeScope;
  const supportedOperations = options?.supportedOperations ?? [
    "get_connection_identity",
    "list_scopes",
    "get_scope",
    "list_atomic_memories",
    "search_memory",
  ];

  const report = {
    connectionId,
    revision: 1,
    checkedAt: Date.now(),
    liveness: { value: { status: "ok" as const }, error: null },
    readiness: { value: null, error: null },
    identity: { value: null, error: null },
    connectionIdentity: {
      value: {
        server_id: `server-${connectionId}`,
        authentication: "disabled" as const,
        access_mode: "disabled" as const,
        principal: null,
      },
      error: null,
    },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: true,
    supportedOperations,
  };

  return {
    generation,
    profiles: [
      {
        id: connectionId,
        revision: 1,
        name: connectionName,
        endpoint: "http://127.0.0.1:8000",
        authentication: "unauthenticated_loopback",
        caPem: null,
        credentialState: "not_required",
      },
    ],
    reports: [report],
    active: {
      connectionId,
      generation,
      report,
      scope: activeScope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

function makeSpaceCatalog(): ScopeDescriptor[] {
  const spaces: ScopeDescriptor[] = [];
  for (let i = 1; i <= 62; i += 1) {
    const padded = String(i).padStart(3, "0");
    if (i === 12) {
      spaces.push(
        makeScope(
          "scope-team-alpha-release-assistant-2027-01",
          "Release Assistant",
        ),
      );
    } else if (i === 56) {
      spaces.push(
        makeScope(
          "scope-team-beta-release-assistant-2027-02",
          "Release Assistant",
        ),
      );
    } else {
      spaces.push(makeScope(`scope-${padded}`, `Project Space ${padded}`));
    }
  }
  return spaces;
}

function serveCatalog(catalog: ScopeDescriptor[]) {
  return async (
    _generation: number,
    query: string,
    cursor: string | null,
  ): Promise<ScopePage> => {
    const needle = query.trim().toLocaleLowerCase();
    const filtered = needle
      ? catalog.filter((scope) =>
          scope.title.toLocaleLowerCase().includes(needle),
        )
      : catalog;
    const start = cursor ? Number(cursor) : 0;
    const slice = filtered.slice(start, start + 50);
    const nextOffset = start + 50;
    return {
      items: slice,
      next_cursor: nextOffset < filtered.length ? String(nextOffset) : null,
    };
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  globalThis.localStorage.clear();
});

test.each(["en", "zh"] as const)(
  "finds a duplicate-named space beyond page one by keyboard and updates title, indicator, and content (%s)",
  async (language) => {
    globalThis.localStorage.setItem("desktop-language", language);
    const catalog = makeSpaceCatalog();
    const alpha = catalog[11];
    const beta = catalog[55];
    const initial = makeConnectedState({
      generation: 1,
      activeScope: makeScope("scope-000-default", "Default Workspace"),
    });
    const switched = makeConnectedState({
      generation: 2,
      activeScope: beta,
    });

    const memoriesByGeneration: Record<number, string> = {
      1: "Default workspace onboarding note",
      2: "Beta team release checklist memory",
    };

    vi.mocked(desktopApi.state).mockResolvedValue(initial);
    vi.mocked(desktopApi.scopes).mockImplementation(serveCatalog(catalog));
    vi.mocked(desktopApi.selectScope).mockResolvedValue(switched);
    vi.mocked(desktopApi.listMemories).mockImplementation(async (gen) => {
      const record: AtomicMemoryRecord = {
        artifact: {
          family: "atomic-memory",
          artifact_id: `art-${gen}`,
          revision: 1,
        },
        kind: "note",
        text: memoriesByGeneration[gen] ?? "Unknown",
        state: "active",
        state_version: 1,
        merged_into_id: null,
      };
      return {
        items: [record],
        next_cursor: null,
      };
    });

    const user = userEvent.setup();
    render(<App />);

    // Open Memories so we can verify displayed content changes after switching spaces.
    await user.click(
      await screen.findByRole("button", {
        name: language === "zh" ? "记忆" : "Memories",
      }),
    );
    expect(
      await screen.findByText("Default workspace onboarding note"),
    ).toBeTruthy();

    const triggerName =
      language === "zh"
        ? "当前记忆空间: Default Workspace"
        : "Current memory space: Default Workspace";
    const trigger = screen.getByRole("button", { name: triggerName });
    trigger.focus();
    await user.keyboard("{Enter}");

    // Initial page 1 load has 50 spaces, so beta (item 56) is not yet listed.
    const searchInput = await screen.findByRole("searchbox", {
      name: language === "zh" ? "按名称搜索空间" : "Search spaces by name",
    });
    expect(document.activeElement).toBe(searchInput);
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "", null);
    expect(screen.queryByText(beta.scope_id)).toBeNull();

    // Type a contiguous part of the title (with leading/trailing spaces trimmed before IPC).
    await user.type(searchInput, "  Assistant  ");
    await waitFor(() => {
      expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Assistant", null);
    });

    const menu = screen.getByRole("menu");
    const matchesSection = menu.querySelector(
      '[data-section="matches"]',
    ) as HTMLElement;
    const currentSection = menu.querySelector(
      '[data-section="current"]',
    ) as HTMLElement;
    expect(matchesSection).toBeTruthy();
    expect(currentSection).toBeTruthy();

    // Both identically named spaces appear with full distinguishing IDs in matches.
    const matchItems = within(matchesSection).getAllByRole("menuitemradio");
    expect(matchItems).toHaveLength(2);
    expect(matchItems[0].textContent).toContain(alpha.title);
    expect(matchItems[0].textContent).toContain(alpha.scope_id);
    expect(matchItems[1].textContent).toContain(beta.title);
    expect(matchItems[1].textContent).toContain(beta.scope_id);

    // The nonmatching active space is isolated in its own section and never counts as a match.
    expect(within(matchesSection).queryByText("Default Workspace")).toBeNull();
    expect(
      within(currentSection).getByRole("menuitemradio", {
        name: /Default Workspace/,
      }),
    ).toBeTruthy();

    // Use only the keyboard to choose the second matching space (beta).
    await user.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(matchItems[0]);
    await user.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(matchItems[1]);
    await user.keyboard("{Enter}");

    expect(desktopApi.selectScope).toHaveBeenCalledWith(1, beta.scope_id);

    // Top bar title and displayed Memories content update to the target space.
    const updatedTriggerName =
      language === "zh"
        ? "当前记忆空间: Release Assistant"
        : "Current memory space: Release Assistant";
    const updatedTrigger = await screen.findByRole("button", {
      name: updatedTriggerName,
    });
    expect(
      await screen.findByText("Beta team release checklist memory"),
    ).toBeTruthy();

    // Reopen and confirm the check mark is on beta's exact ID, not alpha's.
    await user.click(updatedTrigger);
    const reopenedInput = await screen.findByRole("searchbox");
    await user.type(reopenedInput, "Release Assistant");
    await waitFor(() => {
      expect(desktopApi.scopes).toHaveBeenLastCalledWith(
        2,
        "Release Assistant",
        null,
      );
    });
    const reopenedMatches = within(
      screen.getByRole("menu").querySelector('[data-section="matches"]')!,
    ).getAllByRole("menuitemradio");
    expect(reopenedMatches[0].getAttribute("aria-checked")).toBe("false");
    expect(reopenedMatches[1].getAttribute("aria-checked")).toBe("true");
  },
);

test("clearing the query restores the normal list and resets the pagination cursor", async () => {
  const catalog = makeSpaceCatalog();
  const state = makeConnectedState({
    generation: 1,
    activeScope: makeScope("scope-000-default", "Default Workspace"),
  });
  vi.mocked(desktopApi.scopes).mockImplementation(serveCatalog(catalog));

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Default Workspace",
    }),
  );
  const input = await screen.findByRole("searchbox", {
    name: "Search spaces by name",
  });
  await waitFor(() => {
    expect(
      screen.getByRole("menuitem", { name: "Load more spaces" }),
    ).toBeTruthy();
  });

  // Search narrows results to the two Release Assistant matches.
  await user.type(input, "Release Assistant");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(
      1,
      "Release Assistant",
      null,
    );
  });
  expect(
    within(
      screen.getByRole("menu").querySelector('[data-section="matches"]')!,
    ).getAllByRole("menuitemradio"),
  ).toHaveLength(2);

  // Clicking Clear immediately restores page 1 of the unfiltered list.
  await user.click(screen.getByRole("button", { name: "Clear search" }));
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "", null);
  });
  expect(input).toHaveProperty("value", "");
  expect(
    screen.getByRole("menuitem", { name: "Load more spaces" }),
  ).toBeTruthy();
});

test("deduplicates paginated search results and resets cursor when editing the query", async () => {
  const state = makeConnectedState({
    generation: 1,
    activeScope: makeScope("scope-active", "Active Space"),
  });
  const r1 = makeScope("scope-rel-1", "Release One");
  const r2 = makeScope("scope-rel-2", "Release Two");
  const r3 = makeScope("scope-rel-3", "Release Three");
  const v2 = makeScope("scope-rel-v2", "Release v2");

  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, query, cursor) => {
      if (query === "") return { items: [r1], next_cursor: null };
      if (query === "Release" && cursor === null) {
        return { items: [r1, r2], next_cursor: "rel-page-2" };
      }
      if (query === "Release" && cursor === "rel-page-2") {
        return { items: [r2, r3], next_cursor: null };
      }
      if (query === "Release v2" && cursor === null) {
        return { items: [v2], next_cursor: null };
      }
      return { items: [], next_cursor: null };
    },
  );

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );
  const input = await screen.findByRole("searchbox");
  await user.type(input, "Release");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Release", null);
  });

  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(
      1,
      "Release",
      "rel-page-2",
    );
  });

  const matchesAfterPage2 = within(
    screen.getByRole("menu").querySelector('[data-section="matches"]')!,
  ).getAllByRole("menuitemradio");
  expect(matchesAfterPage2).toHaveLength(3);
  expect(
    matchesAfterPage2.filter((el) => el.textContent?.includes("scope-rel-2")),
  ).toHaveLength(1);

  // Editing the query resets cursor to null.
  await user.type(input, " v2");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Release v2", null);
  });
  expect(
    within(
      screen.getByRole("menu").querySelector('[data-section="matches"]')!,
    ).getAllByRole("menuitemradio"),
  ).toHaveLength(1);
});

test("ignores late responses from an older query and from a previous server connection", async () => {
  const initialScope = makeScope("scope-active", "Active Space");
  const stateGen1 = makeConnectedState({
    generation: 1,
    activeScope: initialScope,
    connectionId: "conn-1",
    connectionName: "Server One",
  });
  const stateGen2 = makeConnectedState({
    generation: 2,
    activeScope: makeScope("scope-server-2", "Server Two Active"),
    connectionId: "conn-2",
    connectionName: "Server Two",
  });

  const olderQueryReply = deferred<ScopePage>();
  const newerQueryReply = deferred<ScopePage>();
  const previousConnReply = deferred<ScopePage>();

  vi.mocked(desktopApi.scopes).mockImplementation((gen, query) => {
    if (gen === 1 && query === "") {
      return Promise.resolve({ items: [initialScope], next_cursor: null });
    }
    if (gen === 1 && query === "Alpha") return olderQueryReply.promise;
    if (gen === 1 && query === "Beta") return newerQueryReply.promise;
    if (gen === 1 && query === "Gamma") return previousConnReply.promise;
    if (gen === 2 && query === "") {
      return Promise.resolve({
        items: [makeScope("scope-conn2-item", "Conn2 Space")],
        next_cursor: null,
      });
    }
    return Promise.resolve({ items: [], next_cursor: null });
  });

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={stateGen1}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );
  const input = await screen.findByRole("searchbox");

  // Issue query "Alpha" and leave it pending.
  await user.type(input, "Alpha");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Alpha", null);
  });

  // Replace with query "Beta" before "Alpha" returns.
  await user.clear(input);
  await user.type(input, "Beta");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Beta", null);
  });

  // Newer query resolves first.
  await act(async () => {
    newerQueryReply.resolve({
      items: [makeScope("scope-beta", "Beta Space")],
      next_cursor: null,
    });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();

  // Older query resolves late: must NOT overwrite Beta results.
  await act(async () => {
    olderQueryReply.resolve({
      items: [makeScope("scope-alpha-stale", "Stale Alpha Space")],
      next_cursor: null,
    });
  });
  expect(screen.queryByText(/Stale Alpha Space/)).toBeNull();
  expect(
    screen.getByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();

  // Start another pending query on connection generation 1, then switch to connection generation 2.
  await user.clear(input);
  await user.type(input, "Gamma");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Gamma", null);
  });

  rerender(
    <TopBar
      state={stateGen2}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledWith(2, "", null);
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Conn2 Space/ }),
  ).toBeTruthy();

  // Late reply from previous server connection resolves: must NOT overwrite generation 2.
  await act(async () => {
    previousConnReply.resolve({
      items: [makeScope("scope-old-conn", "Old Connection Space")],
      next_cursor: null,
    });
  });
  expect(screen.queryByText(/Old Connection Space/)).toBeNull();
  expect(
    screen.getByRole("menuitemradio", { name: /Conn2 Space/ }),
  ).toBeTruthy();
});

test("restoring the previous query before debounce returns its settled results without getting stuck", async () => {
  const release = makeScope("scope-rel", "Release Assistant");
  const state = makeConnectedState({
    generation: 1,
    activeScope: makeScope("scope-default", "Default"),
  });
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "Release") return { items: [release], next_cursor: null };
    return { items: [], next_cursor: null };
  });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Default" }),
  );
  const input = await screen.findByRole("searchbox");
  await user.type(input, "Release");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Release", null);
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Assistant/ }),
  ).toBeTruthy();

  const callsBeforeEdit = vi.mocked(desktopApi.scopes).mock.calls.length;
  // Edit to "Releasex" and immediately backspace back to "Release" before debounce fires.
  fireEvent.change(input, { target: { value: "Releasex" } });
  fireEvent.change(input, { target: { value: "Release" } });

  expect(
    screen.getByRole("menuitemradio", { name: /Release Assistant/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Searching spaces…")).toBeNull();
  expect(vi.mocked(desktopApi.scopes).mock.calls.length).toBe(callsBeforeEdit);
});

test("handles empty results, retryable failure, Escape cancel, and IME composition without altering active space", async () => {
  const activeScope = makeScope("scope-active", "Original Active");
  const targetScope = makeScope("scope-target", "Unique Match");
  const state = makeConnectedState({
    generation: 1,
    activeScope,
  });
  const onSelectScope = vi.fn(async () => undefined);

  let failOnce = true;
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "") return { items: [activeScope], next_cursor: null };
    if (query === "NoSuchSpace") return { items: [], next_cursor: null };
    if (query === "Flaky") {
      if (failOnce) {
        failOnce = false;
        throw { code: "network" };
      }
      return { items: [targetScope], next_cursor: null };
    }
    if (query === "Unique") return { items: [targetScope], next_cursor: null };
    return { items: [], next_cursor: null };
  });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Original Active",
  });
  await user.click(trigger);
  const input = await screen.findByRole("searchbox");

  // 1. Empty search results: nonmatching active space never counts as a match.
  await user.type(input, "NoSuchSpace");
  expect(
    await screen.findByText('No spaces match "NoSuchSpace".'),
  ).toBeTruthy();
  expect(
    screen.getByRole("menu").querySelector('[data-section="matches"]'),
  ).toBeNull();
  await user.keyboard("{Enter}");
  expect(onSelectScope).not.toHaveBeenCalled();

  // 2. Failed request shows error and inline retry without closing or changing active space.
  await user.clear(input);
  await user.type(input, "Flaky");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  const retryButton = screen.getByRole("menuitem", { name: "Retry search" });
  await user.click(retryButton);
  expect(
    await screen.findByRole("menuitemradio", { name: /Unique Match/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();

  // 3. IME composition Enter (both isComposing:true and Safari post-composition keyCode:229)
  // leaves the picker open and never selects the single match.
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: "Enter", isComposing: true });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, { key: "Enter", isComposing: false, keyCode: 229 });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();

  // 4. Escape cancels without changing active space and returns focus to the trigger.
  await user.keyboard("{Escape}");
  await waitFor(() => {
    expect(screen.queryByRole("menu")).toBeNull();
  });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Original Active",
    }),
  ).toBeTruthy();

  // 5. Reopen, search single match, and press normal Enter to select it.
  await user.click(trigger);
  const reopenedInput = await screen.findByRole("searchbox");
  await user.type(reopenedInput, "Unique");
  expect(
    await screen.findByRole("menuitemradio", { name: /Unique Match/ }),
  ).toBeTruthy();
  fireEvent.keyDown(reopenedInput, {
    key: "Enter",
    isComposing: false,
    keyCode: 13,
  });
  expect(onSelectScope).toHaveBeenCalledWith(1, targetScope.scope_id);
});

test("without list permission sends zero list requests and preserves exact-ID switching", async () => {
  const activeScope = makeScope("scope-active", "Active Space");
  const state = makeConnectedState({
    generation: 1,
    activeScope,
    supportedOperations: ["get_connection_identity", "get_scope"],
  });
  const onSelectScope = vi.fn(async () => undefined);

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );

  expect(desktopApi.scopes).not.toHaveBeenCalled();
  expect(screen.queryByRole("searchbox")).toBeNull();
  expect(
    screen.getByText("Space search is unavailable without list permission."),
  ).toBeTruthy();

  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = await screen.findByRole("dialog", {
    name: "Select space by ID",
  });
  const idInput = within(dialog).getByRole("textbox", { name: "Space ID" });
  await user.type(idInput, "scope-exact-99{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-exact-99");
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

test("handles expired search cursors, whitespace-only queries, long IDs, and server-side forbidden errors separately", async () => {
  const activeScope = makeScope(
    "scope-org-platform-long-identifier-current-000",
    "Very Long Shared Memory Space Title For Platform Release Operations",
  );
  const longA = makeScope(
    "scope-org-platform-long-identifier-team-alpha-suffix-001",
    "Very Long Shared Memory Space Title For Platform Release Operations",
  );
  const longB = makeScope(
    "scope-org-platform-long-identifier-team-beta-suffix-002",
    "Very Long Shared Memory Space Title For Platform Release Operations",
  );
  const state = makeConnectedState({
    generation: 1,
    activeScope,
  });

  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [activeScope], next_cursor: null })
    .mockResolvedValueOnce({ items: [longA], next_cursor: "expired-search-c2" })
    .mockRejectedValueOnce({ code: "cursor_expired" })
    .mockResolvedValueOnce({ items: [longA, longB], next_cursor: null });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: `Current memory space: ${activeScope.title}`,
    }),
  );
  const input = await screen.findByRole("searchbox");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenCalledTimes(1);
  });

  // Whitespace-only input does not send an invalid query_field-only request.
  await user.type(input, "   ");
  await new Promise((resolve) => globalThis.setTimeout(resolve, 240));
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);

  // Search returns a paginated result whose cursor expires; restart preserves the query with cursor=null.
  await user.clear(input);
  await user.type(input, "Platform Release");
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(
      1,
      "Platform Release",
      null,
    );
  });
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  expect(
    await screen.findByText(
      "This pagination cursor is no longer valid. Start again from the first page.",
    ),
  ).toBeTruthy();

  await user.click(
    screen.getByRole("menuitem", { name: "Search again from the first page" }),
  );
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(
      1,
      "Platform Release",
      null,
    );
  });

  // Both long IDs are rendered in full so identical long titles remain distinguishable.
  expect(screen.getByText(longA.scope_id)).toBeTruthy();
  expect(screen.getByText(longB.scope_id)).toBeTruthy();
});

test("treats server-side forbidden list_scopes separately from retryable errors and keeps exact-ID switching usable", async () => {
  const activeScope = makeScope("scope-active", "Active Space");
  const state = makeConnectedState({
    generation: 1,
    activeScope,
  });
  const onSelectScope = vi.fn(async () => undefined);
  vi.mocked(desktopApi.scopes).mockRejectedValue({ code: "forbidden" });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );
  expect(
    await screen.findByText("This identity cannot perform this operation."),
  ).toBeTruthy();
  expect(screen.queryByRole("menuitem", { name: "Retry search" })).toBeNull();
  expect(screen.getByRole("searchbox")).toHaveProperty("readOnly", true);

  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = await screen.findByRole("dialog", {
    name: "Select space by ID",
  });
  const idInput = within(dialog).getByRole("textbox", { name: "Space ID" });
  await user.type(idInput, "scope-direct-42{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-direct-42");
});
