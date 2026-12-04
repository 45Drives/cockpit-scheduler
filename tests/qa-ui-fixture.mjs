/**
 * Isolated real-component fixture for QA regressions; never connects to Cockpit.
 * Run: node tests/qa-ui-fixture.mjs, then open http://127.0.0.1:5187/qa.
 * Modes: ?mode=settings|remote|custom|zfs|logs (default: dashboard).
 */
import { createServer } from 'vite';
import vue from '@vitejs/plugin-vue';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const root = fileURLToPath(new URL('../scheduler', import.meta.url));
process.chdir(root);
const mocks = {
  lib: `
    export const server = {};
    export const unwrap = async value => value;
    export class Command {}
    export class File {
      constructor(_server, path) { this.path = path; }
      async read() { return '#!/bin/bash\\necho original'; }
      async write(body) { window.qaWrites.push([this.path, body]); }
    }
  `,
  ui: `
    export class Notification {
      constructor(title, message, level) { Object.assign(this, {title, message, level}); }
    }
    export const pushNotification = item => window.qaNotifications.push(item);
  `,
  commands: `
    export const withCommandSlot = async fn => fn();
    export const execCommand = async argv => {
      window.qaCommands.push(argv);
      let stdout = '{}';
      if (argv.includes('pools')) stdout = '{"success":true,"pools":["tank"]}';
      if (argv.includes('datasets')) stdout = '{"success":true,"datasets":["tank/data"]}';
      if (argv.includes('cat')) stdout = '';
      return {stdout, stderr:'', exitStatus:0, proc:{exitStatus:0}};
    };
    export const execCommandWithStdin = execCommand;
  `,
};

const entry = `
  import {createApp, h, ref, provide} from 'vue';
  import {createPinia} from 'pinia';
  import '@45drives/houston-common-css/src/index.css';
  import '/src/assets/scheduler.css';
  import SchedulerView from '/src/views/SchedulerView.vue';
  import SchedulerSettings from '/src/components/modals/SchedulerSettings.vue';
  import CreateRemote from '/src/components/modals/CreateRemote.vue';
  import CustomTaskParams from '/src/components/parameters/task-parameters/CustomTaskParams.vue';
  import ParameterInput from '/src/components/parameters/ParameterInput.vue';
  import LogView from '/src/components/modals/LogView.vue';
  import * as keys from '/src/keys/injection-keys.ts';
  import {Scheduler} from '/src/models/Scheduler.ts';
  import {TaskExecutionLog, TaskExecutionResult} from '/src/models/TaskLog.ts';
  import * as tasks from '/src/models/Tasks.ts';
  import {ParameterNode, StringParameter} from '/src/models/Parameters.ts';

  window.qaNotifications = []; window.qaCommands = []; window.qaWrites = [];
  window.cockpit = {user: async()=>({id:0,groups:['wheel']}), permission:()=>({allowed:true}),
    dbus:()=>({subscribe:()=>{},close:()=>{}})};
  const mode = new URLSearchParams(location.search).get('mode') || 'dashboard';
  const open = ref(false);
  const component = ref();
  const customTemplate = new tasks.CustomTaskTemplate();
  const customParams = new ParameterNode('Custom Task Config','customTaskConfig')
    .addChild(new StringParameter('Command','command','/bin/bash -c "echo original"'));
  const task = new tasks.TaskInstance('qa_task', customTemplate, customParams,
    new tasks.TaskSchedule(true, [], false), '');
  const templates = [new tasks.ZFSReplicationTaskTemplate(), customTemplate,
    new tasks.CloudSyncTaskTemplate()];
  const instances = ref([task]);
  const scheduler = new Scheduler(templates, instances.value);
  scheduler.getDisplayMeta = async()=>({unit:'qa_task',statusText:'Active (Pending)',lastRunMs:0});
  scheduler.loadTaskInstances = async()=>{};
  let attempts = 0;
  const remoteManager = {createRemote:async()=>{
    attempts++;
    if(attempts===1) throw new Error('Rejected invalid remote name');
    return {};
  }};
  TaskExecutionLog.prototype.getLatestEntryFor = async()=>new TaskExecutionResult(0,'fixture log',0,0);
  TaskExecutionLog.prototype.getEntriesFor = async()=>[];
  TaskExecutionLog.prototype.getDebugLog = async()=>'fixture debug log';
  TaskExecutionLog.prototype.clearLogsForTask = async()=>({success:true,message:'cleared'});
  window.qa = {scheduler, task, TaskExecutionLog, customTemplate,
    component, open, get attempts(){return attempts}};
  createApp({
    setup() {
      provide(keys.loadingInjectionKey,ref(false));
      provide(keys.schedulerInjectionKey,scheduler);
      provide(keys.taskInstancesInjectionKey,instances);
      provide(keys.taskTemplatesInjectionKey,templates);
      provide(keys.remoteManagerInjectionKey,remoteManager);
      provide(keys.rcloneRemotesInjectionKey,ref([]));
      provide(keys.logInjectionKey,new TaskExecutionLog([]));
      provide(keys.truncateTextInjectionKey,ref(''));
      provide('show-create-remote',open);
      provide('parameters',ref());
      provide('errors',ref([]));
      provide('show-log-view',open);
      const renderContent = () => {
        const common = {ref:component,onClose:()=>open.value=false};
        if(mode==='settings') return h(SchedulerSettings,{...common,showSettings:true});
        if(mode==='remote') return h(CreateRemote,common);
        if(mode==='custom') return h(CustomTaskParams,{...common,task,parameterSchema:customTemplate.parameterSchema});
        if(mode==='zfs') return h(ParameterInput,{...common,selectedTemplate:templates[0]});
        if(mode==='logs') return h(LogView,{...common,task,idKey:'qa-logs'});
        return h(SchedulerView);
      };
      return () => h('main',{class:'bg-default text-default p-4',style:'margin-left:224px;min-height:100vh'},
        mode==='dashboard' ? [renderContent()] : [
          h('button',{id:'opener',class:'btn btn-secondary',onClick:()=>open.value=true},'Open fixture'),
          open.value ? renderContent() : null
        ]);
    }
  }).use(createPinia()).mount('#app');
`;

const server = await createServer({
  configFile: false,
  root,
  resolve: { dedupe: ['vue'], alias: { '@': path.join(root, 'src') } },
  define: {
    __APP_VERSION__: JSON.stringify('qa-fixture'),
    __VUE_OPTIONS_API__: true,
    __VUE_PROD_DEVTOOLS__: false,
    __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: false,
  },
  plugins: [{
    name: 'qa-isolated-backend',
    enforce: 'pre',
    resolveId(id) {
      if (id === '@45drives/houston-common-lib') return '\0qa:lib';
      if (id === '@45drives/houston-common-ui') return '\0qa:ui';
      if (id.endsWith('/commandGate') || id.endsWith('/commandGate.ts')) return '\0qa:commands';
      if (id === '/qa-entry.js') return '\0qa:entry';
    },
    load(id) {
      if (id === '\0qa:entry') return entry;
      if (id.startsWith('\0qa:')) return mocks[id.slice(4)];
    },
    configureServer(server) {
      server.middlewares.use('/qa', (_req, res) => {
        res.setHeader('Content-Type', 'text/html');
        res.end('<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head><body><div id="app"></div><script type="module" src="/qa-entry.js"></script></body></html>');
      });
    },
  }, vue()],
  server: { host: '127.0.0.1', port: 5187, strictPort: true, fs: { allow: [path.dirname(root)] } },
});
await server.listen();
console.log('QA fixture ready at http://127.0.0.1:5187/qa');
