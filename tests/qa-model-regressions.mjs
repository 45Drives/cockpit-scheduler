// Run with: node --test tests/qa-model-regressions.mjs
import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { compileScript, parse } from '@vue/compiler-sfc';

const root = fileURLToPath(new URL('..', import.meta.url));
const compiled = await build({
  stdin: {
    contents: `
      export {Scheduler} from './scheduler/src/models/Scheduler.ts';
      export {TaskExecutionLog} from './scheduler/src/models/TaskLog.ts';
      export {TaskInstance, TaskSchedule, CustomTaskTemplate} from './scheduler/src/models/Tasks.ts';
      export {ParameterNode} from './scheduler/src/models/Parameters.ts';
      export {default as CustomTaskParams} from './scheduler/src/components/parameters/task-parameters/CustomTaskParams.vue';
      export {default as SchedulerView} from './scheduler/src/views/SchedulerView.vue';
      export {default as TaskInstanceTableRow} from './scheduler/src/components/table/TaskInstanceTableRow.vue';
      export * as injectionKeys from './scheduler/src/keys/injection-keys.ts';
      export {createRenderer, ref, nextTick} from 'vue';
    `,
    resolveDir: root,
  },
  bundle: true,
  write: false,
  platform: 'node',
  format: 'esm',
  loader: { '.css': 'empty' },
  plugins: [{
    name: 'isolated-backend',
    setup(plugin) {
      plugin.onResolve({ filter: /@45drives\/houston-common-lib$/ }, () => ({ path: 'lib', namespace: 'mock' }));
      plugin.onResolve({ filter: /\/commandGate$/ }, () => ({ path: 'commands', namespace: 'mock' }));
      plugin.onResolve({ filter: /@45drives\/houston-common-ui$/ }, () => ({ path: 'ui', namespace: 'mock' }));
      plugin.onLoad({ filter: /\.vue$/ }, async args => {
        if (!['CustomTaskParams.vue', 'SchedulerView.vue', 'TaskInstanceTableRow.vue'].includes(path.basename(args.path))) {
          return { contents: 'export default {};', loader: 'js' };
        }
        const { descriptor } = parse(await readFile(args.path, 'utf8'), { filename: args.path });
        return { contents: compileScript(descriptor, { id: args.path }).content, loader: 'ts' };
      });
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
          export class NotFound extends Error {}
          export class File {
            constructor(_server, path) { this.path = path; }
            async write(body) { globalThis.qaState.writes.push([this.path, body]); }
          }
        ` : args.path === 'ui' ? `
          export class Notification {
            constructor(title, message, level) { Object.assign(this, {title, message, level}); }
          }
          export const pushNotification = item => globalThis.qaState.notifications.push(item);
        ` : `
          export const withCommandSlot = async fn => fn();
          export const execCommand = async argv => {
            globalThis.qaState.commands.push(argv);
            if (globalThis.qaState.failCleanup && argv[0] === 'rm') throw new Error('Permission denied');
            const stdout = argv[0] === 'systemctl' && argv[1] === 'show' ? globalThis.qaState.serviceShow ?? '' : '';
            return {stdout,stderr:'',exitStatus:0,proc:{exitStatus:0}};
          };
          export const execCommandWithStdin = execCommand;
        `,
      }));
    },
  }],
});
const { Scheduler, TaskExecutionLog, TaskInstance, TaskSchedule, CustomTaskTemplate, ParameterNode,
  CustomTaskParams, SchedulerView, TaskInstanceTableRow, injectionKeys, createRenderer, ref, nextTick } =
  await import(`data:text/javascript;base64,${Buffer.from(compiled.outputFiles[0].text).toString('base64')}`);

beforeEach(() => {
  globalThis.qaState = { commands: [], writes: [], notifications: [], failCleanup: false };
  globalThis.cockpit = {
    hidden: true,
    addEventListener() {},
    removeEventListener() {},
    dbus: () => ({ call: async () => {}, subscribe() {}, close() {} }),
  };
  globalThis.window = {
    cockpit: globalThis.cockpit,
    setTimeout: fn => setTimeout(fn, 60_000).unref(),
    setInterval: fn => setInterval(fn, 60_000).unref(),
  };
});

const renderer = createRenderer({
  createComment: text => ({ text }),
  insert() {},
  remove() {},
  parentNode: () => null,
  nextSibling: () => null,
});

function mountSetup(component, props, provides = []) {
  const app = renderer.createApp({ ...component, render: () => null }, props);
  for (const [key, value] of provides) app.provide(key, value);
  const vm = app.mount({});
  return { app, vm, state: vm.$.setupState };
}

function customForm(t) {
  const parameters = ref();
  const errors = ref([]);
  const mounted = mountSetup(CustomTaskParams, {
    parameterSchema: new CustomTaskTemplate().parameterSchema,
  }, [['parameters', parameters], ['errors', errors]]);
  t.after(() => mounted.app.unmount());
  return { ...mounted, parameters, errors };
}

test('a custom script path saves without loading file contents', t => {
  const form = customForm(t);
  form.state.scriptEntries[0].filePath = '/tmp/test script.sh';
  form.state.validateParams();
  assert.deepEqual(form.errors.value, []);
  const values = Object.fromEntries(form.parameters.value.children.map(p => [p.key, p.value]));
  assert.equal(values.filePath_flag, true);
  assert.equal(values.filePath, '/tmp/test script.sh');
  assert.equal(values.command, '');
});

test('a multi-script task preserves path-only entries alongside inline commands', t => {
  const form = customForm(t);
  form.state.scriptEntries[0].filePath = '/tmp/first.py';
  form.state.addEntry();
  form.state.scriptEntries[1].content = 'echo second';
  form.state.addEntry();
  form.state.scriptEntries[2].filePath = '/tmp/third.sh';
  form.state.validateParams();
  assert.deepEqual(form.errors.value, []);
  const scripts = form.parameters.value.children.find(p => p.key === 'scripts').value;
  assert.deepEqual(JSON.parse(scripts), [
    { filePath: '/tmp/first.py' }, { command: 'echo second' }, { filePath: '/tmp/third.sh' },
  ]);
});

test('loaded multi-line script edits remain script content rather than an external path', t => {
  const form = customForm(t);
  Object.assign(form.state.scriptEntries[0], {
    filePath: '/tmp/original.sh', externalPath: '/tmp/original.sh',
    content: '#!/bin/sh\necho edited', scriptLoaded: true,
  });
  form.state.validateParams();
  const values = Object.fromEntries(form.parameters.value.children.map(p => [p.key, p.value]));
  assert.equal(values.filePath_flag, false);
  assert.equal(values.command, '#!/bin/sh\necho edited');
});

test('invalid path-only scripts are rejected instead of saving an empty command', t => {
  const form = customForm(t);
  form.state.scriptEntries[0].filePath = '/tmp/not-a-script.txt';
  form.state.validateParams();
  assert.equal(form.errors.value.length, 1);
  assert.equal(form.parameters.value, undefined);
});

for (const hidden of [false, true]) {
  for (const failed of [false, true]) {
    test(`short manual ${failed ? 'failure' : 'success'} refreshes the expanded row with hidden=${hidden}`, async t => {
      cockpit.hidden = hidden;
      const task = new TaskInstance('qa_short_run', new CustomTaskTemplate(),
        new ParameterNode('Custom', 'customTaskConfig'), new TaskSchedule(false, []), '');
      const previous = Date.UTC(2026, 11, 3, 10);
      const completed = previous + 60_000;
      let lastRunMs = previous;
      let outcome = 'Completed';
      const scheduler = {
        getDisplayMeta: async () => ({ statusText: outcome, lastRunMs }),
        formatLocal: ms => String(ms),
        runTaskNow: async () => {
          lastRunMs = completed;
          outcome = failed ? 'Failed' : 'Completed';
          return outcome;
        },
      };
      const view = mountSetup(SchedulerView, {}, [
        [injectionKeys.schedulerInjectionKey, scheduler],
        [injectionKeys.taskInstancesInjectionKey, ref([task])],
        [injectionKeys.loadingInjectionKey, ref(false)],
      ]);
      t.after(() => view.app.unmount());
      const row = mountSetup(TaskInstanceTableRow, { task, isExpanded: true }, [
        [injectionKeys.schedulerInjectionKey, scheduler],
        [injectionKeys.logInjectionKey, {
          getLatestStatusFor: async () => ({
            finishDate: new Date(lastRunMs).toISOString(), exitCode: outcome === 'Failed' ? 1 : 0,
          }),
        }],
      ]);
      t.after(() => row.app.unmount());
      await new Promise(resolve => setImmediate(resolve));
      await nextTick();
      assert.equal(row.state.lastRunText, `Completed at ${previous}`);
      view.state.selectedTask = task;
      view.state.selectedRowIndex = 0;
      view.state.expandedTaskName = task.name;
      view.state.taskTableRow = [row.vm];
      const poller = new TaskExecutionLog([]);
      const unit = await poller.fullUnitNameForLogs(task);
      poller.primeServiceShow(unit, failed ? 'ActiveState=inactive\nExecMainStatus=0' : 'ActiveState=failed\nExecMainStatus=90');
      qaState.serviceShow = failed ? 'ActiveState=failed\nExecMainStatus=90' : 'ActiveState=inactive\nExecMainStatus=0';
      await view.state.runNowYes();
      assert.equal(view.state.globalLive.lastRunFor(task), `${outcome} at ${completed}`);
      assert.equal(row.state.lastRunText, `${outcome} at ${completed}`);
      assert.equal(row.state.statusText, failed ? 'Failed' : 'Completed (manual)');
      assert.deepEqual(qaState.notifications.map(n => n.title), [
        'Task Started', failed ? 'Task Failed' : 'Task Successful',
      ]);
    });
  }
}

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

test('multiline Custom Task commands pass import precheck and reach registration', async () => {
  const scheduler = new Scheduler([], []);
  let registrations = 0;
  scheduler.registerTaskInstance = async () => { registrations++; };
  const ok = await scheduler.importTasks(JSON.stringify({ tasks: [{
    name: 'qa_multiline', template: 'CustomTask',
    parameters: { customTaskConfig_command: 'echo one\necho two', customTaskConfig_command_flag: 'true' },
    schedule: {},
  }] }));
  assert.deepEqual(ok.errors, []);
  assert.deepEqual(ok.imported, ['qa_multiline']);
  assert.equal(registrations, 1);

  const bad = await scheduler.importTasks(JSON.stringify({ tasks: [{
    name: 'qa_nul', template: 'CustomTask',
    parameters: { customTaskConfig_command: 'echo one\necho\0two' }, schedule: {},
  }] }));
  assert.equal(bad.errors.length, 1);
  assert.equal(registrations, 1);

  for (const backend of ['legacy', 'daemon']) {
    qaState.writes = [];
    const real = new Scheduler([], []);
    await real.init();
    real.backend = backend;
    const imported = await real.importTasks(JSON.stringify({ tasks: [{
      name: 'qa_multiline', template: 'CustomTask',
      parameters: { customTaskConfig_command: 'echo one\necho two', customTaskConfig_command_flag: 'true' },
      schedule: {},
    }] }));
    assert.deepEqual(imported.errors, [], backend);
    const script = qaState.writes.find(([p]) => p.endsWith('/user_scripts/qa_multiline.sh'));
    assert.equal(script?.[1], '#!/bin/bash\necho one\necho two', backend);
  }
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
