/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
(root => {
  'use strict';

  const CANONICAL_UINT = /^(0|[1-9]\d*)$/;

  function parseNonNegativeInteger(value) {
    if (typeof value === 'number') {
      return Number.isSafeInteger(value) && value >= 0 ? value : null;
    }
    if (typeof value === 'string' && CANONICAL_UINT.test(value)) {
      const parsed = Number(value);
      return Number.isSafeInteger(parsed) ? parsed : null;
    }
    return null;
  }

  function parseProgressSnapshot(raw) {
    if (!raw || typeof raw !== 'object') {
      return {valid: false, reason: 'missing'};
    }
    const availability = typeof raw.availability === 'string' ? raw.availability : '';
    if (availability && availability !== 'available') {
      return {valid: false, reason: 'unavailable'};
    }
    const hasCursor = raw.cursor !== undefined && raw.cursor !== null && raw.cursor !== '';
    const hasHead = raw.head !== undefined && raw.head !== null && raw.head !== '';
    if (!hasCursor && !hasHead) {
      return {valid: false, reason: 'missing'};
    }
    if (availability !== 'available') {
      return {valid: false, reason: 'unavailable'};
    }
    const cursor = parseNonNegativeInteger(raw.cursor);
    const head = parseNonNegativeInteger(raw.head);
    if (cursor === null || head === null) {
      return {valid: false, reason: 'invalid'};
    }
    if (cursor > head) {
      return {valid: false, reason: 'inconsistent'};
    }
    return {valid: true, cursor, head};
  }

  function isSameAtomicMemorySwap(currentHref, destinationHref, currentScope, currentFamily) {
    if (currentFamily !== 'atomic-memory' || !currentScope || !destinationHref) return false;
    let currentUrl;
    let destinationUrl;
    try {
      currentUrl = new URL(currentHref);
      destinationUrl = new URL(destinationHref, currentUrl);
    } catch {
      return false;
    }
    if (destinationUrl.origin !== currentUrl.origin) return false;
    if (destinationUrl.pathname !== currentUrl.pathname) return false;
    if (destinationUrl.searchParams.has('scope')) {
      return destinationUrl.searchParams.get('scope') === currentScope;
    }
    return !currentUrl.searchParams.has('scope');
  }

  function createBatchTracker(scope, family, initialTarget = null) {
    let target = parseNonNegativeInteger(initialTarget);
    let lastValid = null;
    let latestFresh = false;
    let staleReason = null;

    function getView() {
      const active = target !== null;
      const cursor = lastValid ? lastValid.cursor : null;
      const head = lastValid ? lastValid.head : null;
      const completed = active && lastValid !== null && lastValid.cursor >= target;
      const hasNewerInputs = active && lastValid !== null && lastValid.head > target;
      let phase = 'inactive';
      if (active) {
        if (lastValid === null) {
          phase = 'pending_reading';
        } else if (completed) {
          phase = hasNewerInputs ? 'complete_with_newer' : 'complete';
        } else {
          phase = hasNewerInputs ? 'in_progress_with_newer' : 'in_progress';
        }
      }
      return {
        scope,
        family,
        active,
        target,
        cursor,
        head,
        fresh: latestFresh,
        retained: !latestFresh && lastValid !== null,
        staleReason,
        canStart: !active && latestFresh && lastValid !== null,
        canReset: active && latestFresh && lastValid !== null,
        canCancel: active,
        completed,
        hasNewerInputs,
        phase,
      };
    }

    function applySnapshot(raw) {
      if (raw && typeof raw === 'object') {
        if (raw.scope !== undefined && raw.scope !== scope) return getView();
        if (raw.family !== undefined && raw.family !== family) return getView();
      }
      const parsed = parseProgressSnapshot(raw);
      if (parsed.valid) {
        lastValid = {cursor: parsed.cursor, head: parsed.head};
        latestFresh = true;
        staleReason = null;
      } else {
        latestFresh = false;
        staleReason = parsed.reason;
      }
      return getView();
    }

    function applyRefreshFailure() {
      latestFresh = false;
      staleReason = 'failed';
      return getView();
    }

    function applyAccessLoss() {
      target = null;
      lastValid = null;
      latestFresh = false;
      staleReason = null;
      return getView();
    }

    function start() {
      if (target !== null || !latestFresh || !lastValid) return false;
      target = lastValid.head;
      return true;
    }

    function reset() {
      if (target === null || !latestFresh || !lastValid) return false;
      target = lastValid.head;
      return true;
    }

    function cancel() {
      target = null;
      return getView();
    }

    function getHandoffTarget() {
      return target;
    }

    return {
      applySnapshot,
      applyRefreshFailure,
      applyAccessLoss,
      start,
      reset,
      cancel,
      getHandoffTarget,
      getView,
    };
  }

  const api = {
    parseNonNegativeInteger,
    parseProgressSnapshot,
    isSameAtomicMemorySwap,
    createBatchTracker,
  };

  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  }
  root.PowerContextBatchTracker = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
