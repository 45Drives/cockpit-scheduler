// Run with: node --test tests/qa-model-regressions.mjs
import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const root = fileURLToPath(new URL('..', import.meta.url));
const compiled = await build({
  stdin: {
    contents: `
      export {Scheduler} from './scheduler/src/models/Scheduler.ts';
      export {TaskExecutionLog} from './scheduler/src/models/TaskLog.ts';
      export {TaskInstance, TaskSchedule, CustomTaskTemplate} from './scheduler/src/models/Tasks.ts';
      export {ParameterNode} from './scheduler/src/models/Parameters.ts';
    `,
    resolveDir: root,
  },
  bundle: true,
  write: false,
  platform: 'node',
  format: 'esm',
  plugins: [{
    name: 'isolated-backend',
    setup(plugin) {
      plugin.onResolve({ filter: /@45drives\/houston-common-lib$/ }, () => ({ path: 'lib', namespace: 'mock' }));
      plugin.onResolve({ filter: /\/commandGate$/ }, () => ({ path: 'commands', namespace: 'mock' }));
      plugin.onResolve({ filter: /\.py\?raw$/ }, args => ({
        path: path.resolve(args.resolveDir, args.path.slice(0, -4)), namespace: 'raw',
      }));
      plugin.onLoad({ filter: /.*/, namespace: 'raw' }, async args => ({
        contents: await readFile(args.path, 'utf8'), loader: 'text',
      }));
      plugin.onLoad({ filter: /.*/, namespace: 'mock' }, args => ({
        contents: args.path === 'lib' ? `
          export const server = {};
          export const unwrap = async value => value;
          export class Command {}
          export class File {
            constructor(_server, path) { this.path = path; }
            async write(body) { globalThis.qaState.writes.push([this.path, body]); }
          }
        ` : `
          export const withCommandSlot = async fn => fn();
          export const execCommand = async argv => {
            globalThis.qaState.commands.push(argv);
            if (globalThis.qaState.failCleanup && argv[0] === 'rm') throw new Error('Permission denied');
            return {stdout:'',stderr:'',exitStatus:0,proc:{exitStatus:0}};
          };
          export const execCommandWithStdin = execCommand;
        `,
      }));
    },
  }],
});
const { Scheduler, TaskExecutionLog, TaskInstance, TaskSchedule, CustomTaskTemplate, ParameterNode } =
  await import(`data:text/javascript;base64,${Buffer.from(compiled.outputFiles[0].text).toString('base64')}`);

beforeEach(() => {
  globalThis.qaState = { commands: [], writes: [], failCleanup: false };
  globalThis.cockpit = { dbus: () => ({ call: async () => {} }) };
});

test('invalid imported env is rejected before creating a user script or registering a task', async () => {
  const scheduler = new Scheduler([], []);
  let registrations = 0;
  scheduler.registerTaskInstance = async () => { registrations++; };
  for (const parameters of [
    { customTaskConfig_filePath: 'bad\nInjected=yes' },
    { customTaskConfig_filePath: 'bad\rpath' },
    { customTaskConfig_filePath: 'bad\0path' },
    { 'BAD KEY': 'value' },
  ]) {
    const result = await scheduler.importTasks(JSON.stringify({ tasks: [{
      name: 'qa_import', template: 'CustomTask', parameters,
      userScriptBody: '#!/bin/bash\necho original', schedule: {},
    }] }));
    assert.equal(result.errors.length, 1);
    assert.deepEqual(result.imported, []);
  }
  assert.equal(registrations, 0);
  assert.deepEqual(qaState.writes, []);
  assert.deepEqual(qaState.commands, []);
});

test('valid imported scripts still reach registration', async () => {
  const scheduler = new Scheduler([], []);
  let registrations = 0;
  scheduler.registerTaskInstance = async () => { registrations++; };
  const result = await scheduler.importTasks(JSON.stringify({ tasks: [{
    name: 'qa_import', template: 'CustomTask',
    parameters: { customTaskConfig_filePath: '/opt/45drives/houston/scheduler/user_scripts/qa_import.sh' },
    userScriptBody: '#!/bin/bash\necho original', schedule: {},
  }] }));
  assert.deepEqual(result.errors, []);
  assert.deepEqual(result.imported, ['qa_import']);
  assert.equal(registrations, 1);
  assert.equal(qaState.writes[0][1], '#!/bin/bash\necho original');
});

test('legacy and daemon deletion remove only the per-task debug log', async () => {
  const task = new TaskInstance('qa_task', new CustomTaskTemplate(), new ParameterNode('Custom', 'customTaskConfig'),
    new TaskSchedule(false, []), '');
  for (const backend of ['legacy', 'daemon']) {
    qaState.commands = [];
    const scheduler = new Scheduler([], []);
    await scheduler.init();
    scheduler.backend = backend;
    await scheduler.unregisterTaskInstance(task);
    const logs = qaState.commands.filter(argv => argv[0] === 'rm' && argv.at(-1).startsWith('/tmp/'));
    assert.deepEqual(logs, [['rm', '-f', '--', '/tmp/custom_task_debug_qa_task.log']]);
  }
});

test('debug-log cleanup failures propagate rather than reporting success', async () => {
  qaState.failCleanup = true;
  const task = new TaskInstance('qa_task', new CustomTaskTemplate(), new ParameterNode('Custom', 'customTaskConfig'),
    new TaskSchedule(false, []), '');
  await assert.rejects(new TaskExecutionLog([]).removeDebugLogForTask(task), /Permission denied/);
});
