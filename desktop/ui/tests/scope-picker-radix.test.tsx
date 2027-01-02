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
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TopBar } from "../src/app/TopBar";
import type { DesktopState, ScopeDescriptor } from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

// Exercise the real Radix DropdownMenu portal, roving focus, and Escape/Enter handling.
vi.unmock("radix-ui");

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    scopes: vi.fn(),
    cancelScopes: vi.fn(async () => undefined),
    state: vi.fn(async () => null),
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

function makeState(activeScope: ScopeDescriptor): DesktopState {
  const report = {
    connectionId: "conn-1",
    revision: 1,
    checkedAt: Date.now(),
    liveness: { value: { status: "ok" as const }, error: null },
    readiness: { value: null, error: null },
    identity: { value: null, error: null },
    connectionIdentity: {
      value: {
        server_id: "server-1",
        authentication: "disabled" as const,
        access_mode: "disabled" as const,
        principal: null,
      },
      error: null,
    },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: true,
    supportedOperations: [
      "get_connection_identity",
      "list_scopes",
      "get_scope",
    ],
  };
  return {
    generation: 1,
    profiles: [
      {
        id: "conn-1",
        revision: 1,
        name: "Local Server",
        endpoint: "http://127.0.0.1:8000",
        authentication: "unauthenticated_loopback",
        caPem: null,
        credentialState: "not_required",
      },
    ],
    reports: [report],
    active: {
      connectionId: "conn-1",
      generation: 1,
      report,
      scope: activeScope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

test("real Radix DropdownMenu keeps input focus while typing, navigates duplicates with arrows, and guards IME composition", async () => {
  const activeScope = makeScope("scope-default", "Alpha Default");
  const dupA = makeScope("scope-release-team-alpha-001", "Release Assistant");
  const dupB = makeScope("scope-release-team-beta-002", "Release Assistant");
  const single = makeScope("scope-zh-release", "发布助手");
  const onSelectScope = vi.fn(async () => undefined);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "") {
      return { items: [activeScope, dupA], next_cursor: "p2" };
    }
    if (query === "Release") {
      return { items: [dupA, dupB], next_cursor: null };
    }
    if (query === "发布") {
      return { items: [single], next_cursor: null };
    }
    return { items: [], next_cursor: null };
  });

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(activeScope)}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Alpha Default",
  });
  await user.click(trigger);

  const input = await screen.findByRole("searchbox", {
    name: "Search spaces by name",
  });
  await waitFor(() => {
    expect(document.activeElement).toBe(input);
  });

  // Typing characters that match menu item initials ("R", "a") must stay inside the search input.
  await user.type(input, "Release");
  expect(document.activeElement).toBe(input);
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Release", null);
  });

  const secondDup = await screen.findByRole("menuitemradio", {
    name: /scope-release-team-beta-002/,
  });
  const firstDup = screen.getByRole("menuitemradio", {
    name: /scope-release-team-alpha-001/,
  });

  // ArrowDown moves focus from search input to first match, then second match, and ArrowUp returns to input.
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(firstDup);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(input);
  await user.keyboard("{ArrowDown}{ArrowDown}");
  expect(document.activeElement).toBe(secondDup);

  // Enter selects the focused duplicate item and closes the real Radix menu.
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, dupB.scope_id);
  await waitFor(() => {
    expect(screen.queryByRole("menu")).toBeNull();
  });

  // Reopen to verify IME composition (including Safari post-composition keyCode 229) and Escape cancel.
  onSelectScope.mockClear();
  await user.click(trigger);
  const input2 = await screen.findByRole("searchbox", {
    name: "Search spaces by name",
  });
  await waitFor(() => {
    expect(document.activeElement).toBe(input2);
  });

  fireEvent.compositionStart(input2);
  fireEvent.change(input2, { target: { value: "发布" } });
  await waitFor(() => {
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "发布", null);
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /scope-zh-release/ }),
  ).toBeTruthy();

  // Enter while composing and Safari post-composition Enter (keyCode 229) both leave the real menu open.
  fireEvent.keyDown(input2, { key: "Enter", isComposing: true });
  fireEvent.keyDown(input2, { key: "ArrowDown", isComposing: true });
  fireEvent.keyDown(input2, { key: "Escape", isComposing: true });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();
  expect(document.activeElement).toBe(input2);

  fireEvent.compositionEnd(input2);
  fireEvent.keyDown(input2, { key: "Enter", isComposing: false, keyCode: 229 });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();

  // A separate normal Enter after composition ends selects the single Chinese match.
  fireEvent.keyDown(input2, { key: "Enter", isComposing: false, keyCode: 13 });
  expect(onSelectScope).toHaveBeenCalledWith(1, single.scope_id);
  await waitFor(() => {
    expect(screen.queryByRole("menu")).toBeNull();
  });

  // Reopen and verify Escape closes the real Radix menu without selecting.
  onSelectScope.mockClear();
  await user.click(trigger);
  await screen.findByRole("searchbox", { name: "Search spaces by name" });
  await user.keyboard("{Escape}");
  await waitFor(() => {
    expect(screen.queryByRole("menu")).toBeNull();
  });
  expect(onSelectScope).not.toHaveBeenCalled();
});
