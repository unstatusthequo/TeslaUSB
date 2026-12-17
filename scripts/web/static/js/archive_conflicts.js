(function () {
    'use strict';

    const panel = document.getElementById('archive-conflicts');
    const count = document.getElementById('conflict-count');
    const form = document.getElementById('conflict-unlock');
    const input = document.getElementById('conflict-key');
    const refresh = document.getElementById('conflict-refresh');
    const lock = document.getElementById('conflict-lock');
    const status = document.getElementById('conflict-status');
    const report = document.getElementById('conflict-report');
    const secure = window.top === window && window.isSecureContext &&
        (location.protocol === 'https:' || ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname));
    const endpoint = '/api/jobs/conflicts';
    let key = '';
    let pending;

    function element(tag, text, className) {
        const el = document.createElement(tag);
        if (text) el.textContent = text;
        if (className) el.className = className;
        return el;
    }

    function button(label, onClick, style = 'secondary') {
        const btn = element('button', label, 'btn btn-' + style);
        btn.type = 'button';
        btn.addEventListener('click', onClick);
        return btn;
    }

    function evidence(title, lines) {
        const block = element('div');
        block.append(element('strong', title));
        for (const line of lines) block.append(element('div', line));
        return block;
    }

    function size(bytes) {
        return bytes == null ? 'unknown size' : bytes.toLocaleString() + ' bytes';
    }

    function caseCard(item) {
        const card = element('article', '', 'job-card');
        card.append(element('h3', item.path, 'job-identifier'), element('strong', item.reason));
        const facts = element('div', '', 'review-evidence');
        facts.append(
            evidence('Archive jobs', item.jobs.map(job => {
                const modified = job.mtime == null ? 'unknown' : new Date(job.mtime * 1000).toLocaleString();
                return `#${job.id} · ${job.alias} · ${job.status} · ${size(job.size)} · modified ${modified}`;
            })),
            evidence('Current sources', item.sources.map(file =>
                `${file.alias} · ${file.status} · ${size(file.size)}`)),
            evidence('Archive', [`${item.archive.status} · ${size(item.archive.size)}`]),
            evidence('Partial files', item.partials.length ? item.partials : ['None reported'])
        );
        card.append(facts, element('p', item.next_step));

        const actions = element('div', '', 'review-controls');
        if (item.can_recheck) {
            actions.append(button('Recheck', () => load({revision: item.revision, action: 'recheck'})));
        }
        if (item.can_preserve) {
            const preserve = button('Preserve versions', () => {
                actions.hidden = true;
                confirmation.hidden = false;
                cancel.focus();
            }, 'primary');
            actions.append(preserve);
            const confirmation = element('div', '', 'review-controls');
            confirmation.hidden = true;
            const cancel = button('Leave pending', () => {
                confirmation.hidden = true;
                actions.hidden = false;
                preserve.focus();
            });
            confirmation.append(
                element('div', 'The worker will copy each available version, including the existing archive, ' +
                    'to separate protected files under ' + item.directory + '/ in the archive. ' +
                    'Originals, partial files and completed jobs stay unchanged. Only jobs with available ' +
                    'sources (' + item.covered.map(id => '#' + id).join(', ') + ') close as preserved. ' +
                    'Unavailable jobs stay pending. This cannot verify or recover an older recording.'),
                cancel,
                button('Confirm preservation', () => load({
                    revision: item.revision, action: 'preserve', confirmed: true,
                }), 'primary')
            );
            card.append(confirmation);
        }
        if (actions.childElementCount) card.append(actions);
        return card;
    }

    function render(data) {
        count.textContent = data.count + ' open';
        count.classList.toggle('open', data.count > 0);
        if (!key) return;
        if (data.cases.length) {
            report.append(element('p', 'Matching sizes and modification times cannot prove an older clip is ' +
                'identical. Recheck asks the worker to retry after conditions change. Lock this view to leave jobs pending.'));
            for (const item of data.cases) report.append(caseCard(item));
        } else {
            report.append(element('p', 'No open archive conflicts.'));
        }
        report.append(element('h3', 'Recent activity'));
        if (!data.history.length) report.append(element('p', 'No recent decisions.'));
        for (const entry of data.history) {
            const card = element('div', '', 'job-card');
            card.append(element('strong', entry.path, 'job-identifier'),
                element('div', `${entry.when} · ${entry.action} · ${entry.result}`));
            for (const file of entry.outputs) card.append(element('code', file));
            report.append(card);
        }
    }

    function reset() {
        if (pending) pending.abort();
        pending = null;
        key = '';
        input.value = '';
        status.textContent = '';
        report.replaceChildren();
        form.hidden = !secure;
        lock.hidden = true;
        refresh.disabled = false;
    }

    function unavailable() {
        count.classList.remove('open');
        count.textContent = 'Unavailable';
    }

    async function load(decision) {
        if (pending) return;
        pending = new AbortController();
        const {signal} = pending;
        const headers = key ? {'X-Archive-Key': key} : {};
        const options = {headers, signal, cache: 'no-store', redirect: 'error', mode: 'same-origin'};
        report.replaceChildren();
        refresh.disabled = true;
        form.hidden = !secure || !!key;
        lock.hidden = !key;
        status.textContent = decision ? 'Sending request…' : 'Checking conflicts…';
        if (decision) status.focus();
        let result = '';
        try {
            if (decision) {
                const response = await fetch(endpoint, {
                    ...options, method: 'POST', headers: {...headers, 'Content-Type': 'application/json'},
                    body: JSON.stringify(decision),
                });
                const data = await response.json();
                if (signal.aborted) return;
                if (!response.ok) {
                    if (response.status === 403) reset();
                    status.textContent = data.error + ' Refresh before trying again.';
                    return;
                }
                result = data.message;
            }
            const response = await fetch(endpoint, options);
            const data = await response.json();
            if (signal.aborted) return;
            if (!response.ok) {
                if (response.status === 403) reset();
                else unavailable();
                status.textContent = [result, data.error].join(' ').trim();
                return;
            }
            render(data);
            status.textContent = result;
        } catch {
            if (signal.aborted) return;
            report.replaceChildren();
            unavailable();
            status.textContent = (result || 'Could not confirm the current state.') + ' Refresh to check recent activity.';
        } finally {
            if (!signal.aborted) {
                pending = null;
                refresh.disabled = false;
            }
        }
    }

    document.getElementById('conflict-connect').hidden = secure;
    form.addEventListener('submit', event => {
        event.preventDefault();
        if (!secure || pending) return;
        key = input.value;
        input.value = '';
        load();
    });
    refresh.addEventListener('click', () => load());
    lock.addEventListener('click', reset);
    panel.addEventListener('toggle', () => {
        if (!panel.open && (key || input.value)) reset();
    });
    window.addEventListener('pagehide', reset);
    if (location.hash === '#archive-conflicts') panel.open = true;
    load();
})();
