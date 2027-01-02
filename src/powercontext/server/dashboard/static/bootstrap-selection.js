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
  let writeState = 'idle'; // 'idle' | 'submitting' | 'uncertain'

  function allPanels() {
    return Array.from(document.querySelectorAll('[data-bootstrap-selection]'));
  }

  function allForms() {
    return Array.from(document.querySelectorAll('form[data-bootstrap-form]'));
  }

  function findBootstrapForm(target) {
    if (!target) return null;
    if (typeof target.matches === 'function' && target.matches('form[data-bootstrap-form]')) return target;
    return typeof target.closest === 'function' ? target.closest('form[data-bootstrap-form]') : null;
  }

  function closeConfirm(details, restoreFocus) {
    if (!details) return;
    details.open = false;
    if (!restoreFocus) return;
    const summary = details.querySelector('summary');
    if (summary && typeof summary.focus === 'function') summary.focus();
  }

  function setAllSubmitting(pending) {
    allForms().forEach(form => {
      const submit = form.querySelector('[data-bootstrap-submit]');
      if (submit) {
        submit.disabled = pending;
        submit.setAttribute('aria-disabled', pending ? 'true' : 'false');
      }
      const cancel = form.querySelector('[data-bootstrap-cancel]');
      if (cancel) cancel.disabled = pending;
    });
  }

  function markUncertainOutcome() {
    writeState = 'uncertain';
    setAllSubmitting(true);
    allPanels().forEach(panel => {
      panel.setAttribute('data-bootstrap-uncertain', 'true');
      const notice = panel.querySelector('[data-bootstrap-uncertain-notice]');
      if (notice) notice.hidden = false;
      const details = panel.querySelector('details[data-bootstrap-confirm]');
      if (details) {
        closeConfirm(details, false);
        details.hidden = true;
        const toggle = details.querySelector('[data-bootstrap-toggle]');
        if (toggle) toggle.setAttribute('aria-disabled', 'true');
      }
    });
  }

  function hasUncertainPanel() {
    return allPanels().some(panel => panel.getAttribute('data-bootstrap-uncertain') === 'true');
  }

  function resetIdleState() {
    writeState = 'idle';
    setAllSubmitting(false);
  }

  function stripStatusQuery() {
    if (!window.history || typeof window.history.replaceState !== 'function') return;
    try {
      const url = new URL(window.location.href);
      if (!url.searchParams.has('bootstrap_status')) return;
      url.searchParams.delete('bootstrap_status');
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    } catch {
      // Leave location unchanged if history API is restricted.
    }
  }

  document.addEventListener('click', event => {
    const cancel = event.target && event.target.closest ? event.target.closest('[data-bootstrap-cancel]') : null;
    if (cancel) {
      event.preventDefault();
      closeConfirm(cancel.closest('details[data-bootstrap-confirm]'), true);
      return;
    }
    const toggle = event.target && event.target.closest ? event.target.closest('[data-bootstrap-toggle]') : null;
    if (toggle && writeState !== 'idle') {
      event.preventDefault();
    }
  });

  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const active = document.activeElement;
    const details = active && active.closest ? active.closest('details[data-bootstrap-confirm][open]') : null;
    if (!details) return;
    event.preventDefault();
    closeConfirm(details, true);
  });

  document.addEventListener('submit', event => {
    if (event.defaultPrevented) return;
    const form = findBootstrapForm(event.target);
    if (!form) return;
    if (writeState !== 'idle') {
      event.preventDefault();
      return;
    }
    writeState = 'submitting';
    setAllSubmitting(true);
  });

  document.addEventListener('htmx:beforeRequest', event => {
    const form = findBootstrapForm(event.detail && event.detail.elt);
    if (!form) return;
    if (writeState !== 'idle') {
      event.preventDefault();
      return;
    }
    writeState = 'submitting';
    setAllSubmitting(true);
  });

  document.addEventListener('htmx:beforeSend', event => {
    const form = findBootstrapForm(event.detail && event.detail.elt);
    if (!form) return;
    writeState = 'submitting';
    setAllSubmitting(true);
  });

  for (const name of ['htmx:sendError', 'htmx:timeout', 'htmx:sendAbort', 'htmx:responseError']) {
    document.addEventListener(name, event => {
      const form = findBootstrapForm(event.detail && event.detail.elt);
      if (!form || !form.isConnected) return;
      markUncertainOutcome();
    });
  }

  document.addEventListener('htmx:afterRequest', event => {
    const form = findBootstrapForm(event.detail && event.detail.elt);
    if (!form) return;
    if (!form.isConnected) {
      resetIdleState();
      return;
    }
    if (!(event.detail && event.detail.successful)) {
      markUncertainOutcome();
    }
  });

  window.addEventListener('pageshow', () => {
    if (hasUncertainPanel() || writeState === 'uncertain') return;
    resetIdleState();
  });

  document.addEventListener('DOMContentLoaded', stripStatusQuery);
  document.addEventListener('htmx:afterSwap', () => {
    if (!hasUncertainPanel()) resetIdleState();
    stripStatusQuery();
  });
})();
