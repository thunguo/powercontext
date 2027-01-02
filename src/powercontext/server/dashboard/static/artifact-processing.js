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
(() => {
  const trackerApi = globalThis.PowerContextBatchTracker || null;
  const instances = new Map();
  const closing = new WeakMap();
  const requestUrls = new WeakMap();
  let pendingHandoff = null;

  function formatLabel(template, values) {
    if (!template) return '';
    return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (_, key) =>
      values[key] === undefined || values[key] === null ? '' : String(values[key])
    );
  }

  function renderBatch(root, state) {
    if (!state.tracker) return;
    const startButton = root.querySelector('[data-batch-start]');
    const resetButton = root.querySelector('[data-batch-reset]');
    const cancelButton = root.querySelector('[data-batch-cancel]');
    const panel = root.querySelector('[data-batch-panel]');
    if (!startButton || !resetButton || !cancelButton || !panel) return;

    const view = state.tracker.getView();
    if (!view.active) {
      startButton.hidden = false;
      startButton.disabled = state.busy || state.suspended || !view.canStart;
      resetButton.hidden = true;
      resetButton.disabled = true;
      cancelButton.hidden = true;
      cancelButton.disabled = true;
      panel.hidden = true;
      panel.dataset.batchPhase = 'inactive';
      panel.dataset.batchRetainedState = 'false';
      return;
    }

    startButton.hidden = true;
    startButton.disabled = true;
    resetButton.hidden = false;
    resetButton.disabled = state.busy || state.suspended || !view.canReset;
    cancelButton.hidden = false;
    cancelButton.disabled = state.suspended;
    panel.hidden = false;
    panel.dataset.batchPhase = view.phase;
    panel.dataset.batchRetainedState = view.retained ? 'true' : 'false';

    const cursorNode = panel.querySelector('[data-batch-cursor]');
    const targetNode = panel.querySelector('[data-batch-target]');
    const headNode = panel.querySelector('[data-batch-head]');
    const badgeNode = panel.querySelector('[data-batch-badge]');
    const retainedNode = panel.querySelector('[data-batch-retained]');
    const statusNode = panel.querySelector('[data-batch-status]');

    if (cursorNode) cursorNode.textContent = view.cursor === null ? '—' : String(view.cursor);
    if (targetNode) targetNode.textContent = String(view.target);
    if (headNode) headNode.textContent = view.head === null ? '—' : String(view.head);
    if (retainedNode) retainedNode.hidden = !view.retained;

    if (badgeNode) {
      if (view.phase === 'pending_reading') {
        badgeNode.textContent = panel.dataset.labelPendingReading || '';
        badgeNode.className = 'badge bg-secondary-lt';
      } else if (view.completed) {
        badgeNode.textContent = panel.dataset.labelComplete || '';
        badgeNode.className = 'badge bg-green-lt';
      } else {
        badgeNode.textContent = panel.dataset.labelInProgress || '';
        badgeNode.className = 'badge bg-azure-lt';
      }
    }

    if (statusNode) {
      const vars = {target: view.target, head: view.head, cursor: view.cursor};
      let text = '';
      if (view.phase === 'pending_reading') {
        if (view.staleReason === 'failed') {
          text = panel.dataset.labelStatusFailed || '';
        } else if (view.staleReason) {
          text = formatLabel(panel.dataset.labelStatusUnavailableNoHistory, vars);
        } else {
          text = formatLabel(panel.dataset.labelStatusPending, vars);
        }
      } else if (view.phase === 'complete_with_newer') {
        text = formatLabel(panel.dataset.labelStatusCompleteNewer, vars);
      } else if (view.phase === 'complete') {
        text = formatLabel(panel.dataset.labelStatusComplete, vars);
      } else if (view.phase === 'in_progress_with_newer') {
        text = formatLabel(panel.dataset.labelStatusProgressNewer, vars);
      } else {
        text = formatLabel(panel.dataset.labelStatusProgress, vars);
      }
      if (view.retained) {
        const suffix = view.staleReason === 'failed'
          ? panel.dataset.labelStatusFailed
          : panel.dataset.labelStatusInvalid;
        if (suffix) text = text ? `${text} ${suffix}` : suffix;
      }
      statusNode.textContent = text;
    }
  }

  function closeDrawer(root) {
    const drawer = root.querySelector('[data-processing-drawer]');
    if (drawer && closing.has(drawer)) return closing.get(drawer);
    const instance = drawer && tabler.Offcanvas.getInstance(drawer);
    if (!instance) return Promise.resolve();
    if (!drawer.hasAttribute('aria-modal')) {
      instance.dispose();
      return Promise.resolve();
    }
    const closed = new Promise(resolve => {
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        instance.dispose();
        closing.delete(drawer);
        resolve();
      }, {once: true});
      instance.hide();
    });
    closing.set(drawer, closed);
    return closed;
  }

  function expire(root, state, expiresAt = 0) {
    clearTimeout(state.timer);
    const snapshot = root.querySelector('[data-processing-snapshot]');
    if (!snapshot?.dataset.expires) return;
    const remaining = expiresAt - performance.now();
    if (remaining > 0) {
      state.timer = setTimeout(() => expire(root, state, expiresAt), remaining);
      return;
    }
    root.querySelectorAll('[data-processing-executor]').forEach(node => {
      node.textContent = root.dataset.stale;
    });
  }

  function handleAccessLost() {
    pendingHandoff = null;
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      state.controller?.abort();
      state.controller = null;
      state.busy = false;
      clearTimeout(state.timer);
      const result = root.querySelector('[data-processing-result]');
      const feedback = root.querySelector('[data-processing-feedback]');
      const refresh = root.querySelector('[data-processing-refresh]');
      void closeDrawer(root);
      result?.replaceChildren();
      if (feedback) feedback.textContent = root.dataset.denied;
      if (refresh && !state.suspended) refresh.disabled = false;
      root.removeAttribute('aria-busy');
      state.tracker?.applyAccessLoss();
      renderBatch(root, state);
    }
  }

  async function load(root, state) {
    state.controller?.abort();
    const controller = new AbortController();
    state.controller = controller;
    state.busy = true;
    const feedback = root.querySelector('[data-processing-feedback]');
    const result = root.querySelector('[data-processing-result]');
    const refresh = root.querySelector('[data-processing-refresh]');
    refresh.disabled = true;
    root.setAttribute('aria-busy', 'true');
    renderBatch(root, state);
    const requestedAt = performance.now();
    const deadline = setTimeout(() => controller.abort(), 3500);
    try {
      const response = await fetch(root.dataset.url, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if ([401, 403, 404].includes(response.status)) {
        await closeDrawer(root);
        if (!root.isConnected || state.controller !== controller || state.suspended) return;
        result.replaceChildren();
        feedback.textContent = root.dataset.denied;
        state.tracker?.applyAccessLoss();
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const content = document.createElement('template');
      content.innerHTML = await response.text();
      const snapshot = content.content.querySelector('[data-processing-snapshot]');
      if (!snapshot || snapshot.dataset.scope !== root.dataset.scope || snapshot.dataset.family !== root.dataset.family) {
        throw new Error('foreign_snapshot');
      }
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      await closeDrawer(root);
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      result.replaceChildren(content.content);
      feedback.textContent = '';
      const button = root.querySelector('[data-processing-details]');
      const drawer = root.querySelector('[data-processing-drawer]');
      button.addEventListener('click', () => {
        button.setAttribute('aria-expanded', 'true');
        tabler.Offcanvas.getOrCreateInstance(drawer).show();
      });
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        button.setAttribute('aria-expanded', 'false');
        if (button.isConnected && !state.suspended) button.focus();
      });
      state.tracker?.applySnapshot({
        scope: snapshot.dataset.scope,
        family: snapshot.dataset.family,
        availability: snapshot.dataset.progressAvailability ?? '',
        cursor: snapshot.dataset.sourceCursor,
        head: snapshot.dataset.sourceHead,
      });
      // Using request start conservatively includes time spent fetching and rendering the snapshot.
      const lifetime = Date.parse(snapshot.dataset.expires) - Date.parse(snapshot.dataset.queried);
      expire(root, state, requestedAt + lifetime);
    } catch {
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
      state.tracker?.applyRefreshFailure();
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        state.busy = false;
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
        renderBatch(root, state);
      }
    }
  }

  function consumeHandoff(root) {
    if (!pendingHandoff) return null;
    if (
      root.dataset.batchTracking === 'true' &&
      pendingHandoff.scope === root.dataset.scope &&
      pendingHandoff.family === root.dataset.family
    ) {
      const target = pendingHandoff.target;
      pendingHandoff = null;
      return target;
    }
    return null;
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        state.controller?.abort();
        clearTimeout(state.timer);
        void closeDrawer(root);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-artifact-processing]').forEach(root => {
      if (instances.has(root)) return;
      const handedOffTarget = consumeHandoff(root);
      const tracker = root.dataset.batchTracking === 'true' && trackerApi
        ? trackerApi.createBatchTracker(root.dataset.scope, root.dataset.family, handedOffTarget)
        : null;
      const state = {controller: null, timer: null, suspended: false, navigation: null, busy: false, tracker};
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      if (tracker) {
        root.querySelector('[data-batch-start]')?.addEventListener('click', () => {
          if (state.busy || state.suspended) return;
          if (tracker.start()) renderBatch(root, state);
        });
        root.querySelector('[data-batch-reset]')?.addEventListener('click', () => {
          if (state.busy || state.suspended) return;
          if (tracker.reset()) renderBatch(root, state);
        });
        root.querySelector('[data-batch-cancel]')?.addEventListener('click', () => {
          if (state.suspended) return;
          tracker.cancel();
          renderBatch(root, state);
        });
        renderBatch(root, state);
      }
      expire(root, state);
      void load(root, state);
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    if (event.detail.xhr) requestUrls.set(event.detail.xhr, url.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scope = url.searchParams.get('scope');
      const family = url.pathname === '/dashboard/methods' ? url.searchParams.get('kind') || 'experience' : null;
      const scopeChanged = url.searchParams.has('scope') && scope !== root.dataset.scope;
      if (url.pathname !== location.pathname || scopeChanged || (family && family !== root.dataset.family)) {
        pendingHandoff = null;
        state.suspended = true;
        state.busy = false;
        state.tracker?.cancel();
        renderBatch(root, state);
        root.querySelector('[data-processing-refresh]').disabled = true;
        const navigation = event.detail.xhr;
        state.navigation = navigation;
        state.controller?.abort();
        void closeDrawer(root).then(() => {
          if (state.suspended && state.navigation === navigation) {
            root.querySelector('[data-processing-result]')?.replaceChildren();
          }
        });
      }
    }
  });
  document.addEventListener('htmx:beforeSwap', event => {
    const {xhr, target, shouldSwap} = event.detail || {};
    pendingHandoff = null;
    if (!xhr || !target || shouldSwap === false) return;
    if (xhr.status === 401 || xhr.status === 403) {
      handleAccessLost();
      return;
    }
    if (xhr.status < 200 || xhr.status >= 300) return;
    const requestedUrl = requestUrls.get(xhr);
    const responseUrl = xhr.responseURL || requestedUrl;
    for (const [root, state] of instances) {
      if (state.suspended || !state.tracker) continue;
      if (target !== root && !target.contains(root)) continue;
      const pinnedTarget = state.tracker.getHandoffTarget();
      if (pinnedTarget === null) continue;
      if (
        trackerApi &&
        (!requestedUrl || trackerApi.isSameAtomicMemorySwap(location.href, requestedUrl, root.dataset.scope, root.dataset.family)) &&
        trackerApi.isSameAtomicMemorySwap(location.href, responseUrl, root.dataset.scope, root.dataset.family)
      ) {
        pendingHandoff = {
          xhr,
          scope: root.dataset.scope,
          family: root.dataset.family,
          target: pinnedTarget,
        };
      }
    }
  });
  document.addEventListener('htmx:afterSettle', event => {
    if (pendingHandoff && pendingHandoff.xhr === event.detail?.xhr) {
      pendingHandoff = null;
    }
  });
  document.addEventListener('htmx:swapError', event => {
    if (pendingHandoff && pendingHandoff.xhr === event.detail?.xhr) {
      pendingHandoff = null;
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    const {xhr, failed} = event.detail;
    if (pendingHandoff && pendingHandoff.xhr === xhr && (failed || !xhr || xhr.status < 200 || xhr.status >= 300)) {
      pendingHandoff = null;
    }
    if (xhr && (xhr.status === 401 || xhr.status === 403)) {
      handleAccessLost();
      return;
    }
    // If navigation ended without replacing this component (error, disconnect, 204, or cancelled swap), resume reads.
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended || state.navigation !== xhr) continue;
      state.navigation = null;
      state.suspended = false;
      void load(root, state);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      state.busy = false;
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    // Cached pages must not restore an open drawer, a fixed batch target, or a process-local execution claim.
    // Do not clear pendingHandoff here: HTMX fires beforeHistorySave after beforeSwap for boosted same-Scope swaps.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.busy = false;
      state.tracker?.cancel();
      renderBatch(root, state);
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });
  const clearOnHistoryNavigation = () => {
    pendingHandoff = null;
    for (const [root, state] of instances) {
      state.tracker?.cancel();
      renderBatch(root, state);
    }
  };
  window.addEventListener('popstate', clearOnHistoryNavigation);
  document.addEventListener('htmx:historyRestore', clearOnHistoryNavigation);
  document.addEventListener('dashboard:access-lost', handleAccessLost);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
