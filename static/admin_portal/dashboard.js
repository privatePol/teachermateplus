(() => {
  'use strict';
  const interval = 600000;
  const scopeKey = 'TeacherMate+_admin_scope';
  const pollers = [];
  const readScope = () => { try { return localStorage.getItem(scopeKey); } catch (_) { return null; } };
  const initialScope = readScope();
  function poll(card, content, status, apply, {
    period = interval, retainOnFailure = false, onInvalidate = () => {},
    updatedText = 'Updated. Next check in 10 minutes.'
  } = {}) {
    let timer, controller, stopped = false, generation = 0, resume = false;
    function schedule() {
      clearTimeout(timer);
      if (!stopped && !document.hidden) timer = setTimeout(refresh, period);
    }
    function clear(message) {
      content.replaceChildren();
      status.textContent = message;
    }
    function unavailable() {
      if (retainOnFailure) status.textContent = 'Unable to refresh. Displayed counts may be stale.';
      else clear('Unable to verify current requests. Reload to check your connection and sign-in.');
    }
    function invalidate(message) {
      stopped = true;
      generation++;
      clearTimeout(timer);
      controller?.abort();
      clear(message);
      onInvalidate(message);
    }
    async function refresh() {
      if (stopped || document.hidden || controller) return;
      if (initialScope !== readScope()) { invalidate('Scope changed. Reload the dashboard to continue.'); return; }
      const current = controller = new AbortController(), version = generation;
      let expired = false;
      const timeout = setTimeout(() => { expired = true; current.abort(); unavailable(); }, 20000);
      try {
        const response = await fetch(card.dataset.refreshUrl, {
          credentials: 'same-origin', redirect: retainOnFailure ? 'manual' : 'error', signal: current.signal,
          headers: {'X-Requested-With': 'XMLHttpRequest'}, cache: 'no-store'
        });
        if (stopped || expired || document.hidden || version !== generation) return;
        if (initialScope !== readScope()) { invalidate('Scope changed. Reload the dashboard to continue.'); return; }
        if ([401, 403, 409].includes(response.status) || response.type === 'opaqueredirect') {
          invalidate('Access or academic scope changed. Reload the dashboard to continue.'); return;
        }
        if (!response.ok) throw new Error('Unavailable');
        await apply(response, () => {
          if (initialScope !== readScope()) invalidate('Scope changed. Reload the dashboard to continue.');
          return !stopped && !expired && !document.hidden && version === generation;
        });
        if (!stopped && !expired && !document.hidden && version === generation) status.textContent = updatedText;
      } catch (_) {
        if (!document.hidden && !stopped && version === generation) unavailable();
      } finally {
        clearTimeout(timeout);
        if (controller === current) controller = null;
        if (resume && !stopped && !document.hidden) { resume = false; refresh(); }
        else schedule();
      }
    }
    const poller = {invalidate, visibility() {
      clearTimeout(timer);
      generation++;
      if (document.hidden) controller?.abort();
      else {
        // A hidden tab may have missed a scope/permission change. Verify before
        // exposing its previous counts/actions, including when storage is blocked.
        if (!retainOnFailure) clear('Verifying current access and scope…');
        if (!controller) refresh();
        else { resume = true; controller.abort(); }
      }
    }};
    pollers.push(poller);
    schedule();
    return poller;
  }
  const reopen = document.querySelector('#dashboard-reopen');
  if (reopen) poll(reopen, reopen.querySelector('[data-reopen-content]'), reopen.querySelector('[data-reopen-status]'), async (response, valid) => {
    if (!response.headers.get('content-type')?.includes('text/html')) throw new Error('Unavailable');
    const html = await response.text();
    if (valid()) reopen.querySelector('[data-reopen-content]').innerHTML = html;
  });
  const queues = document.querySelector('#dashboard-queue-counts');
  if (queues) poll(queues, queues.querySelector('[data-queue-content]'), queues.querySelector('[data-queue-status]'), async (response, valid) => {
    if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('Unavailable');
    const data = await response.json();
    if (!valid()) return;
    if (data.scope_token !== queues.dataset.scopeToken) throw new Error('Scope mismatch');
    // DOM nodes retained privately allow a verified refresh to restore content
    // cleared while hidden/offline, but never create initially unauthorized cards.
    for (const [name, section] of queueSections) {
      const row = data[name];
      if (row === null) { section.remove(); continue; }
      if (!row || typeof row.configured !== 'boolean' || (row.pending_count !== null && (!Number.isInteger(row.pending_count) || row.pending_count < 0))) throw new Error('Invalid queue');
      const link = section.querySelector('[data-queue-link]');
      if (typeof row.url !== 'string' || !row.url.startsWith('/admin-portal/') || row.url.startsWith('//')) throw new Error('Invalid destination');
      link.href = row.url;
      section.querySelector('[data-queue-count]').textContent = row.pending_count === null ? 'Unavailable' : `${row.pending_count} pending`;
      section.querySelector('[data-queue-config]').hidden = row.configured;
      queues.querySelector('[data-queue-content]').append(section);
    }
  });
  const queueSections = queues ? [...queues.querySelectorAll('[data-queue]')].map(section => [section.dataset.queue, section]) : [];
  function reportDrawer(card, drawer, {loading, onInvalid}) {
    const details = drawer.querySelector('[data-report-details]');
    let detailRequest, trigger;
    function cancelDetails() {
      detailRequest?.abort();
      detailRequest = undefined;
    }
    function showState(message) {
      const status = document.createElement('p');
      status.textContent = message;
      details.replaceChildren(status);
      if (!trigger) return;
      const campus = document.createElement('h3');
      campus.className = 'h6';
      campus.textContent = trigger.textContent.trim();
      details.prepend(campus);
    }
    function invalidateDetails(message) {
      cancelDetails();
      showState(message);
    }
    async function loadDetails(page = 1) {
      cancelDetails();
      if (initialScope !== readScope()) {
        onInvalid('Scope changed. Reload the dashboard to continue.');
        return;
      }
      const current = detailRequest = new AbortController();
      const url = new URL(card.dataset.detailsUrl, window.location.href);
      url.searchParams.set('page', page);
      url.searchParams.set('campus_id', trigger?.dataset.campusId || '');
      showState(loading);
      const timeout = setTimeout(() => current.abort(), 20000);
      try {
        const response = await fetch(url, {
          credentials: 'same-origin', redirect: 'manual', signal: current.signal,
          cache: 'no-store', headers: {'X-Requested-With': 'XMLHttpRequest'},
        });
        if (detailRequest !== current) return;
        if ([401, 403, 409].includes(response.status) || response.type === 'opaqueredirect') {
          onInvalid('Access or academic scope changed. Reload the dashboard to continue.');
          return;
        }
        if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) {
          throw new Error('Details unavailable');
        }
        const html = await response.text();
        if (detailRequest !== current) return;
        if (initialScope !== readScope()) {
          onInvalid('Scope changed. Reload the dashboard to continue.');
          return;
        }
        if (!html.trim()) throw new Error('Empty details response');
        details.innerHTML = html;
        if (page !== 1) {
          details.tabIndex = -1;
          details.focus();
        }
      } catch (_) {
        if (detailRequest === current) showState('Details unavailable. Close and reopen the drawer to retry.');
      } finally {
        clearTimeout(timeout);
        if (detailRequest === current) detailRequest = undefined;
      }
    }
    drawer.addEventListener('show.bs.offcanvas', event => {
      trigger = event.relatedTarget;
      loadDetails();
    });
    drawer.addEventListener('hide.bs.offcanvas', cancelDetails);
    drawer.addEventListener('hidden.bs.offcanvas', () => {
      if (trigger && !trigger.isConnected) card.querySelector('[data-drawer-return]')?.focus();
      trigger = undefined;
      showState('Faculty details are not loaded yet.');
    });
    details.addEventListener('click', event => {
      const button = event.target.closest('[data-details-page]');
      if (button) loadDetails(button.dataset.detailsPage);
    });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        invalidateDetails('Faculty details are not loaded yet.');
        window.bootstrap?.Offcanvas.getInstance(drawer)?.hide();
      }
    });
    return invalidateDetails;
  }
  const acceptance = document.querySelector('#assignment-acceptance');
  if (acceptance) {
    const counts = acceptance.querySelector('[data-acceptance-counts]');
    const checked = acceptance.querySelector('[data-acceptance-checked]');
    const unavailable = acceptance.querySelector('[data-acceptance-unavailable]');
    const template = acceptance.querySelector('[data-acceptance-card]');
    const invalidateDetails = reportDrawer(acceptance, document.querySelector('#assignment-acceptance-drawer'), {
      loading: 'Loading outstanding assignments...',
      onInvalid: message => acceptancePoll.invalidate(message),
    });
    const acceptancePoll = poll(
      acceptance, acceptance.querySelector('[data-acceptance-content]'),
      acceptance.querySelector('[data-acceptance-status]'),
      async (response, valid) => {
        if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('Unavailable');
        const data = await response.json();
        if (!valid()) return;
        const campuses = data.configured ? data.campuses : [];
        // Keep the same buttons in place during ordinary refreshes so keyboard
        // focus and Bootstrap's drawer return target survive count updates.
        const cards = [...counts.children];
        const sameCampuses = campuses.length === cards.length && campuses.every((campus, index) =>
          String(campus.id) === cards[index].querySelector('[data-campus-id]').dataset.campusId);
        const updated = campuses.map((campus, index) => {
          const row = sameCampuses ? cards[index] : template.content.firstElementChild.cloneNode(true);
          const button = row.querySelector('[data-campus-id]');
          row.querySelector('[data-campus-name]').textContent = campus.name;
          row.querySelector('[data-campus-metric]').textContent = `${campus.complete}/${campus.total}`;
          button.dataset.campusId = campus.id;
          button.setAttribute('aria-label', `View faculty assignment acceptance at ${campus.name}`);
          return row;
        });
        if (!sameCampuses) counts.replaceChildren(...updated);
        counts.hidden = !data.configured;
        unavailable.hidden = data.configured;
        checked.textContent = `Last checked ${data.checked_at}`;
      },
      {period: 300000, retainOnFailure: true, onInvalidate: invalidateDetails, updatedText: 'Updates every five minutes.'},
    );
  }
  const accounts = document.querySelector('#faculty-account-review');
  const invalidateAccounts = accounts && reportDrawer(accounts, document.querySelector('#faculty-account-review-drawer'), {
    loading: 'Loading faculty accounts...',
    onInvalid: message => invalidateAccounts(message),
  });
  function invalidate() {
    pollers.forEach(p => p.invalidate('Access or academic scope changed. Reload the dashboard to continue.'));
    invalidateAccounts?.('Access or academic scope changed. Reload the dashboard to continue.');
  }
  document.addEventListener('visibilitychange', () => pollers.forEach(p => p.visibility()));
  window.addEventListener('focus', () => { if (!document.hidden) pollers.forEach(p => p.visibility()); });
  window.addEventListener('admin-scope-changed', invalidate);
  let channel;
  try {
    channel = new BroadcastChannel(scopeKey);
    channel.onmessage = event => {
      if (event.data?.changed || event.data?.scope !== window.adminDashboardScope) invalidate();
    };
  } catch (_) { /* Server token, storage and focus checks remain authoritative. */ }
  window.addEventListener('storage', event => { if (event.key === scopeKey || event.key === null) invalidate(); });
  document.querySelectorAll('.admin-scope-form select').forEach(select => select.addEventListener('change', invalidate));
  window.addEventListener('pagehide', () => { invalidate(); channel?.close(); });
  window.addEventListener('pageshow', event => { if (event.persisted) invalidate(); });
})();
