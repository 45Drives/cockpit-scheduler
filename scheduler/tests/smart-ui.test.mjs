import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';

function liveFunction(path, name, dependencies) {
    const source = readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8');
    const start = new RegExp(`^(?:export )?(?:async )?function ${name}\\(`, 'm').exec(source);
    assert.ok(start, `Live ${name} declaration`);
    const tail = source.slice(start.index);
    const end = /^}\r?$/m.exec(tail);
    const declaration = stripTypeScriptTypes(tail.slice(0, end.index + end[0].length).replace(/^export /, ''));
    return new Function(...Object.keys(dependencies), `${declaration}; return ${name};`)(...Object.values(dependencies));
}

class NotFound extends Error {}

async function initialize(commandResult, task) {
    const commands = [];
    const diskList = { value: [{ name: 'stale' }] };
    const state = {
        diskList, loading: { value: false }, diskUnavailable: { value: false }, diskLoadError: { value: '' },
        selectedDisks: { value: [] }, selectedTestType: { value: '' }, initialParameters: { value: {} },
    };
    const getDisks = liveFunction('composables/utility.ts', 'getDisks', {
        execCommand: async (...args) => {
            commands.push(args);
            if (commandResult instanceof Error) throw commandResult;
            return commandResult;
        },
        NotFound,
    });
    const errors = [];
    const initializeData = liveFunction('components/parameters/task-parameters/SmartTestTaskParams.vue', 'initializeData', {
        ...state, getDisks, props: { task }, console: { error: (...args) => errors.push(args) },
    });
    await initializeData();
    assert.equal(state.loading.value, false);
    assert.deepEqual(commands, [[['lsdev', '-jdHmtTsfcp'], { superuser: 'try' }, false]]);
    return { ...state, errors };
}

test('SMART mount handles absent chassis/tool and successful whitespace without parsing empty JSON', async () => {
    for (const result of [
        { stdout: '', stderr: "Unable to determine server model. Run 'dmap'", exitStatus: 1 },
        { stdout: ' \n', stderr: '', exitStatus: 0 },
        new NotFound('lsdev not found'),
    ]) {
        const state = await initialize(result);
        assert.equal(state.diskUnavailable.value, true);
        assert.equal(state.diskLoadError.value, '');
        assert.deepEqual(state.diskList.value, []);
        assert.deepEqual(state.errors, []);
    }
});

test('SMART mount surfaces genuine command/permission, corrupt JSON and invalid map failures', async () => {
    for (const result of [
        { stdout: '', stderr: 'Permission denied', exitStatus: 1 },
        { stdout: '', stderr: '', exitStatus: 2 },
        { stdout: '{broken', stderr: '', exitStatus: 0 },
        { stdout: '{"rows":{}}', stderr: '', exitStatus: 0 },
        new Error('Bridge disconnected'),
    ]) {
        const state = await initialize(result);
        assert.equal(state.diskUnavailable.value, false);
        assert.match(state.diskLoadError.value, /^Unable to load disks:/);
        assert.equal(state.errors.length, 1);
        assert.deepEqual(state.diskList.value, []);
    }
});

test('SMART mount preserves occupied drive identifiers and edit parameters, and distinguishes empty map', async () => {
    const result = { stdout: JSON.stringify({ rows: [[{ occupied: false }, {
        occupied: true, 'bay-id': '1-1', capacity: '1 TB', 'model-name': 'Disk', disk_type: 'HDD',
        'dev-by-path': '/dev/disk/by-path/test', dev: '/dev/sda', serial: '123', health: 'PASSED', 'temp-c': 25,
    }]] }), stderr: '', exitStatus: 0 };
    const state = await initialize(result, { parameters: { children: [
        { key: 'disks', value: "'/dev/sda', '/dev/sdb'" }, { key: 'testType', value: 'long' },
    ] } });
    assert.deepEqual(state.diskList.value, [{
        name: '1-1', capacity: '1 TB', model: 'Disk', type: 'HDD', phy_path: '/dev/disk/by-path/test',
        sd_path: '/dev/sda', vdev_path: '/dev/disk/by-vdev/1-1', serial: '123', health: 'PASSED', temp: 25,
    }]);
    assert.deepEqual(state.selectedDisks.value, ['/dev/sda', '/dev/sdb']);
    assert.equal(state.selectedTestType.value, 'long');
    const empty = await initialize({ stdout: '{"rows":[]}', stderr: '', exitStatus: 0 });
    assert.equal(empty.diskUnavailable.value, false);
    assert.equal(empty.diskLoadError.value, '');
    assert.deepEqual(empty.diskList.value, []);
});
