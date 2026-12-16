import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

const source = readFileSync(new URL('../src/components/simple/SimpleManageRemotes.vue', import.meta.url), 'utf8');
const handler = stripTypeScriptTypes(source.match(/^function oAuthBtn\([^]*?^}/m)[0]);
const reconnect = new Function('window', 'Notification', 'pushNotification', `
    let activeOAuthHandler;
    const OAUTH_ALLOWED_ORIGIN = 'https://cloud-sync.45d.io';
    ${handler}
    oAuthBtn({ type: 'drive' });
`);

for (const embedded of [true, false]) {
    test(`Reconnect opens one sign-in via ${embedded ? 'Storage Wizard' : 'browser popup'}`, () => {
        const launches = [];
        const origin = 'https://cockpit.test';
        const top = {
            __oauthRelayInstalled: embedded,
            postMessage(message, target) {
                assert.equal(target, origin);
                launches.push([message.type, message.url]);
            },
        };
        reconnect({
            location: { origin }, parent: top, top, addEventListener() {},
            open(url) {
                launches.push(['popup', url]);
                // Electron opens the browser externally but denies the in-app window.
                return embedded ? null : {};
            },
        }, class {}, () => {});
        assert.deepEqual(launches, [[embedded ? '45d-oauth-request' : 'popup', 'https://cloud-sync.45d.io/auth/drive']]);
    });
}
