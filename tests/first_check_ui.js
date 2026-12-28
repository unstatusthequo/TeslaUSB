// Run with node --test tests/first_check_ui.js
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');

const html = readFileSync(__dirname + '/../scripts/web/templates/recording_status.html', 'utf8');
const script = html.split('id="first-check"')[1].split('<script>')[1].split('</script>')[0];

function stages(clip) {
    return {ok: true, json: async () => [
        {name: 'recent_clip', state: 'ok', age_seconds: 90, clip, detail: 'All cameras ready.', next_step: ''},
    ]};
}

async function panel(...responses) {
    const controls = {};
    const requests = [];
    const document = {
        getElementById(id) {
            return controls[id] = {
                dataset: {url: '/api/first-check'},
                addEventListener(event, handler) { this[event] = handler; },
                replaceChildren(...rows) { this.rows = rows; },
                append(row) { this.rows.push(row); },
            };
        },
        createElement() { return {append() {}}; },
    };
    const replies = [stages('first.mp4'), ...responses];
    vm.runInNewContext(script, {document, fetch: async (url, options) => {
        requests.push(options);
        return replies.shift();
    }});
    const refresh = controls['first-refresh'];
    await refresh.click();
    return {requests, refresh, played: controls['first-played'], results: controls['first-results'],
            message: controls['first-message']};
}

test('a pending or failed refresh preserves the last rows', async () => {
    const {results, refresh} = await panel({ok: false, status: 503});
    const old = results.rows[0];
    const pending = refresh.click();
    assert.equal(results.rows[0], old);
    await pending;
    assert.equal(results.rows[0], old);
});

test('confirmation sends the filename independently of the display text', async () => {
    const {requests, played} = await panel({ok: true, status: 204}, stages('first.mp4'));
    await played.click();
    assert.deepEqual(JSON.parse(requests[1].body), {clip: 'first.mp4'});
});

test('a conflict refreshes the candidate and keeps the warning', async () => {
    const {played, results, message} = await panel({ok: false, status: 409}, stages('second.mp4'));
    const old = results.rows[0];
    await played.click();
    assert.equal(results.rows.length, 1);
    assert.notEqual(results.rows[0], old);
    assert.match(message.textContent, /changed.*second\.mp4/);
    assert.doesNotMatch(message.textContent, /saved/);
});
