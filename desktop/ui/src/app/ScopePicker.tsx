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
  useRef,
  type KeyboardEvent as ReactKeyboardEvent,
  type RefObject,
} from "react";
import {
  ChevronsUpDown,
  Pencil,
  Plus,
  RotateCw,
  Search,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { DesktopState, ScopeDescriptor } from "../generated/ipc";
import { connectionError } from "./connection-messages";
import { messages, type Language } from "./messages";
import { SCOPE_SEARCH_MAX_LENGTH, useScopeSearch } from "./useScopeSearch";

const NAVIGABLE_ITEM_SELECTOR =
  '[role="menuitemradio"]:not([disabled]):not([aria-disabled="true"]):not([data-disabled]), [role="menuitem"]:not([disabled]):not([aria-disabled="true"]):not([data-disabled])';

export function isImeComposing(
  event: ReactKeyboardEvent<HTMLElement> | KeyboardEvent,
  composing: boolean,
): boolean {
  const native = ("nativeEvent" in event ? event.nativeEvent : event) as
    | (KeyboardEvent & { keyCode?: number })
    | undefined;
  return Boolean(
    composing ||
      native?.isComposing ||
      event.key === "Process" ||
      native?.key === "Process" ||
      native?.keyCode === 229 ||
      ("keyCode" in event && event.keyCode === 229),
  );
}

type Props = {
  active: ScopeDescriptor | null;
  generation: number;
  open: boolean;
  disabled: boolean;
  canList: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  triggerRef: RefObject<HTMLButtonElement | null>;
  openingDialogRef: RefObject<boolean>;
  onOpenChange: (nextOpen: boolean) => void;
  onState?: (state: DesktopState) => void;
  onSelect: (scopeId: string) => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
};

export function ScopePicker({
  active,
  generation,
  open,
  disabled,
  canList,
  canCreate,
  canRename,
  preview,
  language,
  triggerRef,
  openingDialogRef,
  onOpenChange,
  onState,
  onSelect,
  onSelectById,
  onCreate,
  onRename,
}: Props) {
  const t = messages[language];
  const scopeTitle =
    active?.title ??
    (language === "zh" ? "选择记忆空间" : "Select a memory space");
  const canSearch = canList || preview;
  const searchInputRef = useRef<HTMLInputElement>(null);
  const menuBodyRef = useRef<HTMLDivElement>(null);
  const composingRef = useRef(false);

  const search = useScopeSearch({
    generation,
    open,
    canList,
    preview,
    language,
    onState,
  });

  useEffect(() => {
    if (!open) {
      composingRef.current = false;
      return;
    }
    if (!canSearch) return;
    searchInputRef.current?.focus();
    const frame = globalThis.requestAnimationFrame?.(() => {
      if (
        document.activeElement &&
        menuBodyRef.current?.contains(document.activeElement) &&
        document.activeElement !== searchInputRef.current
      ) {
        return;
      }
      searchInputRef.current?.focus();
    });
    return () => {
      if (frame !== undefined) {
        globalThis.cancelAnimationFrame?.(frame);
      }
    };
  }, [canSearch, generation, open]);

  useEffect(() => {
    if (!open || !canSearch || search.paginationPending) return;
    if (document.activeElement === document.body) {
      searchInputRef.current?.focus();
    }
  }, [canSearch, open, search.paginationPending]);

  const closeAndReturnFocus = useCallback(() => {
    onOpenChange(false);
    globalThis.queueMicrotask(() => {
      triggerRef.current?.focus();
    });
  }, [onOpenChange, triggerRef]);

  const getNavigableItems = useCallback((): HTMLElement[] => {
    const root = menuBodyRef.current;
    if (!root) return [];
    return Array.from(
      root.querySelectorAll<HTMLElement>(NAVIGABLE_ITEM_SELECTOR),
    );
  }, []);

  const focusItemAt = useCallback(
    (index: number) => {
      const items = getNavigableItems();
      if (items.length === 0) return;
      const target =
        index < 0
          ? items[items.length - 1]
          : items[Math.min(index, items.length - 1)];
      target?.focus();
      target?.scrollIntoView({ block: "nearest" });
    },
    [getNavigableItems],
  );

  // Separate matching server results from a nonmatching active space so the active
  // space never counts as a search match and never duplicates an entry in results.
  const activeInResults =
    active !== null &&
    search.items.some((scope) => scope.scope_id === active.scope_id);

  const matchingScopes = activeInResults
    ? search.items.map((scope) =>
        active && scope.scope_id === active.scope_id ? active : scope,
      )
    : search.items;

  const nonmatchingActive = active && !activeInResults ? active : null;
  const showEmptyResults =
    canSearch &&
    !search.loading &&
    search.hasSettled &&
    search.error == null &&
    matchingScopes.length === 0;
  const showMissingPermission = !canSearch;
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  const handleSelectScope = useCallback(
    (scopeId: string) => {
      onSelect(scopeId);
      onOpenChange(false);
    },
    [onOpenChange, onSelect],
  );

  const handleSearchKeyDown = (event: ReactKeyboardEvent<HTMLInputElement>) => {
    if (isImeComposing(event, composingRef.current)) {
      event.stopPropagation();
      return;
    }

    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      focusItemAt(0);
      return;
    }

    if (event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      focusItemAt(-1);
      return;
    }

    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeAndReturnFocus();
      return;
    }

    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      if (search.loading) return;
      if (matchingScopes.length === 1) {
        handleSelectScope(matchingScopes[0].scope_id);
      } else if (matchingScopes.length > 1) {
        focusItemAt(0);
      }
      return;
    }

    if (event.key !== "Tab") {
      // Prevent Radix DropdownMenu typeahead and roving-focus handlers from
      // stealing focus while the user types or edits text in the search field.
      event.stopPropagation();
    }
  };

  const handleMenuKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (isImeComposing(event, composingRef.current)) {
      event.stopPropagation();
      return;
    }

    if (event.target === searchInputRef.current) {
      return;
    }

    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeAndReturnFocus();
      return;
    }

    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      const items = getNavigableItems();
      if (items.length === 0) return;
      event.preventDefault();
      event.stopPropagation();

      const activeEl = document.activeElement as HTMLElement | null;
      const currentIndex = items.findIndex(
        (item) => item === activeEl || (activeEl && item.contains(activeEl)),
      );

      if (event.key === "ArrowDown") {
        if (currentIndex === -1) {
          focusItemAt(0);
        } else if (currentIndex >= items.length - 1) {
          if (canSearch) {
            searchInputRef.current?.focus();
          } else {
            focusItemAt(0);
          }
        } else {
          focusItemAt(currentIndex + 1);
        }
      } else {
        if (currentIndex <= 0) {
          if (canSearch) {
            searchInputRef.current?.focus();
          } else {
            focusItemAt(items.length - 1);
          }
        } else {
          focusItemAt(currentIndex - 1);
        }
      }
      return;
    }

    if (event.key === "Home") {
      event.preventDefault();
      event.stopPropagation();
      focusItemAt(0);
      return;
    }

    if (event.key === "End") {
      event.preventDefault();
      event.stopPropagation();
      focusItemAt(-1);
    }
  };

  const announcement =
    !open || search.loading || search.error != null || showEmptyResults
      ? ""
      : search.hasSettled && canSearch
        ? t.spaceSearchResultsAnnouncement(
            matchingScopes.length,
            search.canLoadMore,
          )
        : "";

  const renderScopeOption = (scope: ScopeDescriptor) => (
    <DropdownMenuRadioItem
      key={scope.scope_id}
      value={scope.scope_id}
      className="menu-item scope-picker-option"
    >
      <span className="min-w-0">
        <span className="scope-picker-item-title block">{scope.title}</span>
        {!preview && (
          <small className="scope-picker-item-id block break-all">
            {scope.scope_id}
          </small>
        )}
      </span>
    </DropdownMenuRadioItem>
  );

  const showNonmatchingActiveBeforeMatches =
    nonmatchingActive !== null && !search.isSearching;
  const showNonmatchingActiveAfterMatches =
    nonmatchingActive !== null && search.isSearching;

  return (
    <DropdownMenu open={open} onOpenChange={onOpenChange}>
      <DropdownMenuTrigger asChild>
        <Button
          variant="context"
          size="sm"
          ref={triggerRef}
          className="context-switcher scope-switcher"
          disabled={disabled}
          aria-label={
            active
              ? `${language === "zh" ? "当前记忆空间" : "Current memory space"}: ${scopeTitle}`
              : scopeTitle
          }
        >
          <span className="context-switcher-label">{scopeTitle}</span>
          <ChevronsUpDown className="context-swap-icon" aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        className={`context-menu scope-picker-menu min-w-[300px] max-w-[380px]${canSearch ? " scope-picker-menu-searchable" : ""}`}
        onEscapeKeyDown={(event) => {
          if (isImeComposing(event, composingRef.current)) {
            event.preventDefault();
          }
        }}
        onCloseAutoFocus={(event) => {
          if (openingDialogRef.current) {
            event.preventDefault();
            openingDialogRef.current = false;
          }
        }}
      >
        <div
          ref={menuBodyRef}
          className="scope-picker-body"
          onKeyDown={handleMenuKeyDown}
        >
          {canSearch && (
            <div className="scope-picker-search">
              <Search className="scope-picker-search-icon" aria-hidden="true" />
              <input
                ref={searchInputRef}
                type="search"
                className="scope-picker-search-input"
                value={search.query}
                maxLength={SCOPE_SEARCH_MAX_LENGTH}
                readOnly={search.permissionDenied}
                autoComplete="off"
                spellCheck={false}
                placeholder={t.searchSpacesPlaceholder}
                aria-label={t.searchSpacesLabel}
                onCompositionStart={() => {
                  composingRef.current = true;
                }}
                onCompositionEnd={() => {
                  composingRef.current = false;
                }}
                onChange={(event) => {
                  if (search.permissionDenied) return;
                  search.setQuery(event.target.value);
                }}
                onKeyDown={handleSearchKeyDown}
              />
              {search.query.length > 0 && !search.permissionDenied && (
                <button
                  type="button"
                  tabIndex={-1}
                  className="scope-picker-search-clear"
                  aria-label={t.clearSpaceSearch}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => {
                    search.clearQuery();
                    searchInputRef.current?.focus();
                  }}
                >
                  <X aria-hidden="true" />
                </button>
              )}
            </div>
          )}

          <span className="sr-only" role="status" aria-live="polite">
            {announcement}
          </span>

          <DropdownMenuRadioGroup
            value={active?.scope_id ?? ""}
            onValueChange={onSelect}
          >
            {showNonmatchingActiveBeforeMatches && (
              <div
                className="scope-picker-section"
                data-section="current"
                aria-label={t.currentSpaceHeading}
              >
                {matchingScopes.length > 0 && (
                  <div
                    className="scope-picker-section-label"
                    role="presentation"
                  >
                    {t.currentSpaceHeading}
                  </div>
                )}
                {renderScopeOption(nonmatchingActive)}
                {matchingScopes.length > 0 && (
                  <DropdownMenuSeparator className="menu-separator" />
                )}
              </div>
            )}

            {matchingScopes.length > 0 && (
              <div
                className="scope-picker-section"
                data-section="matches"
                aria-label={
                  search.isSearching
                    ? t.matchingSpacesHeading
                    : t.availableSpacesHeading
                }
              >
                {search.isSearching && (
                  <div
                    className="scope-picker-section-label"
                    role="presentation"
                  >
                    {t.matchingSpacesHeading}
                  </div>
                )}
                {matchingScopes.map(renderScopeOption)}
              </div>
            )}

            {search.loading && (
              <DropdownMenuItem disabled className="scope-picker-status">
                {search.isSearching ? t.searchingSpaces : t.loadingScopes}
              </DropdownMenuItem>
            )}

            {showEmptyResults && (
              <DropdownMenuItem disabled className="scope-picker-status">
                {search.isSearching
                  ? t.noMatchingSpaces(search.normalizedQuery)
                  : t.noAccessibleSpaces}
              </DropdownMenuItem>
            )}

            {showMissingPermission && (
              <DropdownMenuItem disabled className="scope-picker-status">
                {t.spaceListUnavailable}
              </DropdownMenuItem>
            )}

            {search.error != null && (
              <DropdownMenuItem
                disabled
                className="scope-picker-status scope-picker-status-error"
              >
                {connectionError(search.error, language)}
              </DropdownMenuItem>
            )}

            {search.canRetry && (
              <button
                type="button"
                role="menuitem"
                tabIndex={-1}
                className="scope-picker-retry"
                onClick={() => {
                  search.retry();
                  searchInputRef.current?.focus();
                }}
              >
                <RotateCw aria-hidden="true" />
                <span>{t.retrySpaceSearch}</span>
              </button>
            )}

            {(search.restartRequired || search.canLoadMore) && (
              <DropdownMenuItem
                disabled={search.paginationPending}
                aria-busy={search.paginationPending}
                onSelect={(event) => {
                  event.preventDefault();
                  if (search.paginationPending) return;
                  if (search.restartRequired) {
                    search.restart();
                  } else {
                    search.loadMore();
                  }
                }}
              >
                {search.restartRequired
                  ? t.restartScopeSearch
                  : t.loadMoreSpaces}
              </DropdownMenuItem>
            )}

            {showNonmatchingActiveAfterMatches && (
              <div
                className="scope-picker-section"
                data-section="current"
                aria-label={t.currentSpaceHeading}
              >
                <DropdownMenuSeparator className="menu-separator" />
                <div className="scope-picker-section-label" role="presentation">
                  {t.currentSpaceHeading}
                </div>
                {renderScopeOption(nonmatchingActive)}
              </div>
            )}
          </DropdownMenuRadioGroup>

          {onSelectById && (
            <>
              {(matchingScopes.length > 0 ||
                nonmatchingActive !== null ||
                canSearch ||
                showMissingPermission) && (
                <DropdownMenuSeparator className="menu-separator" />
              )}
              <DropdownMenuItem className="menu-item" onSelect={onSelectById}>
                {t.selectScopeById}
              </DropdownMenuItem>
            </>
          )}

          {showActions && (
            <>
              <DropdownMenuSeparator className="menu-separator" />
              {showRename && active && (
                <DropdownMenuItem
                  className="menu-item context-menu-action"
                  onSelect={() => onRename(active)}
                >
                  <Pencil aria-hidden="true" />
                  {language === "zh"
                    ? "重命名当前空间"
                    : "Rename current space"}
                </DropdownMenuItem>
              )}
              {canCreate && (
                <DropdownMenuItem
                  className="menu-item context-menu-action"
                  onSelect={onCreate}
                >
                  <Plus aria-hidden="true" />
                  {language === "zh" ? "创建记忆空间" : "Create memory space"}
                </DropdownMenuItem>
              )}
            </>
          )}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
