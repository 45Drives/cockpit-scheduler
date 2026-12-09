import { server, unwrap, Command, File } from "@45drives/houston-common-lib"
import { TaskInstance, TaskTemplate, TaskSchedule, ZFSReplicationTaskTemplate, AutomatedSnapshotTaskTemplate, TaskScheduleInterval, RsyncTaskTemplate, ScrubTaskTemplate, SmartTestTemplate, CloudSyncTaskTemplate, CustomTaskTemplate } from './Tasks';
import { ParameterNode, StringParameter, SelectionParameter, IntParameter, BoolParameter, ObjectParameter } from './Parameters';
import { createStandaloneTask, createTaskFiles, createScheduleForTask, removeTask, runTask, formatTemplateName, stopTask, setEnvFlag } from '../composables/utility';
import { TaskExecutionLog, TaskExecutionResult } from './TaskLog';
// commenting out chooseBackend until daemon mode is airtight
// import { chooseBackend } from '../utils/bootstrapBackend';
import { daemon } from '../utils/daemonClient';
import { execCommand, withCommandSlot } from '../utils/commandGate';
import { parseSystemdTimestampUSec, parseLastRunMarker, isUnitRunning, pickLastRunUSec } from './systemdParsing';
// @ts-ignore
import get_tasks_script from '../scripts/get-task-instances.py?raw';

const errorString = (e: any) => e?.message ?? String(e);

export async function runCommand(
    argv: string[],
    opts: { superuser?: "try" | "require" } = { superuser: "try" }
): Promise<{ stdout: string; stderr: string; exitStatus: number }> {
    const { stdout, stderr, exitStatus } = await execCommand(argv, opts);
    return { stdout, stderr, exitStatus };
}

export class Scheduler implements SchedulerType {
    taskTemplates: TaskTemplate[];
    taskInstances: TaskInstance[];

    constructor(taskTemplates: TaskTemplate[], taskInstances: TaskInstance[]) {
        this.taskTemplates = taskTemplates;
        this.taskInstances = taskInstances;
    }

    private backend: 'daemon' | 'legacy' = 'legacy';
    private backendInitialized = false;

    async init() {
        if (this.backendInitialized) return;
        // const picked = await chooseBackend();
        // this.backend = picked.backend;

        // Force legacy backend for this build
        this.backend = 'legacy';
        this.backendInitialized = true;
    }

    private async ensureBackend() {
        if (!this.backendInitialized) {
            try {
                await this.init();
            } catch (e) {
                console.warn('ensureBackend: falling back to legacy:', e);
                this.backend = 'legacy';
                this.backendInitialized = true;
            }
        }
    }

    private async resetFailedQuiet(serviceUnit?: string): Promise<void> {
        try {
            if (!serviceUnit) {
                await execCommand(['systemctl', 'reset-failed'], { superuser: 'try' }, false);
                return;
            }

            const probe = await execCommand(
                ['systemctl', 'show', serviceUnit, '--property=LoadState', '--value'],
                { superuser: 'try' },
                false
            );
            const loadState = probe.stdout.trim().toLowerCase();
            if (probe.exitStatus === 0 && loadState && loadState !== 'not-found') {
                await execCommand(['systemctl', 'reset-failed', serviceUnit], { superuser: 'try' }, false);
            }
        } catch {
            // best-effort cleanup path
        }
    }

    private statusCache = new Map<string, { ts: number; st: any }>();

    private async fetchStatus(ti: TaskInstanceType): Promise<any> {
        const tplKey = this.templateKey(ti, this.normalizeTemplateKey(ti.template.name));
        const key = `${tplKey}:${ti.name}`;
        const now = Date.now();

        const hit = this.statusCache.get(key);
        if (hit && now - hit.ts < 1000) { // 1 second TTL is plenty for UI polling
            return hit.st;
        }

        const st = await daemon.getStatus(tplKey, ti.name);
        this.statusCache.set(key, { ts: now, st });
        return st;
    }


    // === Helpers for daemon branch ===
    private async readTextRoot(path: string): Promise<string> {
        const file = new File(server, path);
        const content = await unwrap(file.read({ superuser: "try" }));
        return content ?? "";
    }

    private isDaemon(): boolean {
        // return this.backend === 'daemon';
        return false;
    }


    private templateKey(ti: TaskInstanceType, hint?: string): string {
        return (ti as any)._templateKey
            || (hint ? this.normalizeTemplateKey(hint) : '')
            || this.normalizeTemplateKey(ti.template.name);
    }

    // single source of truth for unit names
    private async unitNameFor(ti: TaskInstanceType): Promise<string> {
        const key = this.templateKey(ti);
        const scope = (ti as any).scope as ('user' | 'system' | undefined);

        // system/legacy never has _u<uid>, and legacy backend always behaves like "system"
        if (scope === 'system' || !this.isDaemon()) {
            return `houston_scheduler_${key}_${ti.name}`;
        }

        const uid: number = (await (window as any).cockpit.user())?.id;
        return `houston_scheduler_${key}_${ti.name}_u${uid}`;
    }

    private async unitNameFromParts(templateKey: string, taskName: string, scope: 'user' | 'system') {
        if (scope === 'system' || !this.isDaemon())
            return `houston_scheduler_${templateKey}_${taskName}`;
        const uid: number = (await (window as any).cockpit.user())?.id;
        return `houston_scheduler_${templateKey}_${taskName}_u${uid}`;
    }

    private usToMs(us: number): number | 0 {
        return us && Number.isFinite(us) ? Math.floor(us / 1000) : 0;
    }

    private parseListTasks(raw: any): any[] {
        try {
            if (Array.isArray(raw)) {
                if (raw.length === 1 && typeof raw[0] === 'string') {
                    return JSON.parse(raw[0] || '[]');
                }
                return raw;
            }
            const s = typeof raw === 'string' ? raw :
                (raw && typeof raw === 'object' && typeof (raw as any).value === 'string') ? (raw as any).value :
                    (raw && typeof raw.toString === 'function') ? raw.toString() : '';
            return JSON.parse(s || '[]');
        } catch (e) {
            console.warn('ListTasks parse failed:', e, raw);
            return [];
        }
    }

 /*
  * Unified, view-friendly status + timestamps
  * - statusText: (“Active (Pending)”, etc.)
  * - lastRunMs: Date.now()-compatible ms (picked from timer/service)
  * - nextRunMs: optional ms for “Next run” 
  */
    async getDisplayMeta(ti: TaskInstanceType): Promise<{
        unit: string;
        statusText: string;
        lastRunMs: number;       // 0 if unknown
        nextRunMs?: number;      // 0/undefined if unknown
    }> {
        await this.ensureBackend();

        const log = new TaskExecutionLog([]);
        const tplKey = this.templateKey(ti, this.normalizeTemplateKey(ti.template.name));
        const unit = await this.unitNameFor(ti);

        // Helper: read persisted last-run epoch from .lastrun file
        // (written by task scripts; survives disable/enable cycles)
        // Uses failIfNonZero=false so a missing file (cat exit 1) doesn't
        // trigger console.error logging from houston-common.
        const readPersistedLastRun = async (): Promise<{ ms: number; outcome: string }> => {
            try {
                const lastrunPath = `/etc/systemd/system/${unit}.lastrun`;
                const ep = await execCommand(["cat", lastrunPath], { superuser: "try" }, false);
                if (ep.exitStatus !== 0) return { ms: 0, outcome: '' };
                return parseLastRunMarker(ep.stdout);
            } catch {
                return { ms: 0, outcome: '' };
            }
        };

        // systemd reports Result=success for a unit that has never run, so the
        // marker's own outcome is the only way to tell a wiped failure apart
        // from a wiped success.
        const applyPersistedOutcome = (statusText: string, lastRunMs: number, outcome: string, result: string) => {
            if (statusText !== 'Inactive (Disabled)' || !lastRunMs) return statusText;
            if (outcome === 'failed') return 'Failed';
            if (outcome === 'success' || result === 'success') return 'Completed';
            return statusText;
        };

        let timerOut = '', serviceOut = '';
        const preferTimer = !!ti?.schedule?.enabled;

        // Helper: choose which blob to feed into parseTaskStatus
        const pickStatusSource = (t: ReturnType<Scheduler['parseShow']>, s: ReturnType<Scheduler['parseShow']>) => {
            // If the service is clearly running or failed, always show that
            if (s.active === 'deactivating') return serviceOut;
            if (s.active === 'active' && s.sub === 'running') return serviceOut;
            if (s.active === 'failed' || s.sub === 'failed') return serviceOut;
            // During auto-restart after failure, or any non-success result, prefer the service
            if (s.active === 'activating' && s.sub === 'auto-restart') return serviceOut;
            if (s.result && s.result !== 'success' && s.result !== '') return serviceOut;

            // Otherwise, default: timer for scheduled tasks, service for unscheduled
            return preferTimer ? timerOut : serviceOut;
        };

        if (this.isDaemon()) {
            try {
                const st: any = await this.fetchStatus(ti);
                // daemon returns .unit, .timer, .service
                const u = String(st?.unit || unit);
                timerOut = String(st?.timer || '');
                serviceOut = String(st?.service || '');

                const t = this.parseShow(timerOut);
                const s = this.parseShow(serviceOut);

                const source = pickStatusSource(t, s);
                let statusText = await this.parseTaskStatus(source, u, log, ti);

                const lastRunUs = pickLastRunUSec(t.lastTriggerUSec, s.serviceExitUSec, s.serviceStartUSec);
                const nextRunUs = t.nextElapseUSec || 0;
                let lastRunMs = this.usToMs(Number(lastRunUs));
                let persistedOutcome = '';

                // Fallback: read persisted .lastrun file if systemd cleared its timestamps
                if (!lastRunMs) {
                    const persisted = await readPersistedLastRun();
                    lastRunMs = persisted.ms;
                    persistedOutcome = persisted.outcome;
                }

                statusText = applyPersistedOutcome(String(statusText || ''), lastRunMs, persistedOutcome, s.result);

                return {
                    unit: u,
                    statusText: String(statusText || '—'),
                    lastRunMs,
                    nextRunMs: this.usToMs(Number(nextRunUs)),
                };
            } catch {
                // fall back to legacy path below
            }
        }

        // Legacy/direct path: query timer (optional) and service (required)
        try {
            // Timer is optional for manual-only tasks
            try {
                const { stdout, stderr, exitStatus } = await runCommand(
                    [
                        'systemctl', 'show', `${unit}.timer`, '--no-pager',
                        '--property', 'LoadState,ActiveState,SubState,Result,LastTriggerUSec,NextElapseUSecRealtime,MergedUnit',
                    ],
                    { superuser: 'try' }
                );

                if (exitStatus === 0) {
                    timerOut = stdout;
                } else if (!/not found/i.test(stdout) && !/not found/i.test(stderr)) {
                    console.warn(`getDisplayMeta(timer ${unit}):`, stderr || stdout);
                }
            } catch (e) {
                console.warn(`getDisplayMeta(timer ${unit}) error:`, errorString(e));
            }

            // Service is required
            const { stdout, stderr, exitStatus } = await runCommand(
                [
                    'systemctl', 'show', `${unit}.service`, '--no-pager',
                    '--property', 'LoadState,ActiveState,SubState,Result,ActiveEnterTimestampUSec,ActiveEnterTimestamp,ExecMainStartTimestampUSec,ExecMainStartTimestamp,ExecMainExitTimestampUSec,ExecMainExitTimestamp,InactiveEnterTimestampUSec,InactiveEnterTimestamp,InactiveExitTimestamp,StartLimitBurst,NRestarts,MergedUnit,ExecMainStatus,InvocationID',
                ],
                { superuser: 'try' }
            );

            if (exitStatus !== 0) {
                throw new Error(stderr || stdout || `systemctl show ${unit}.service failed with ${exitStatus}`);
            }

            serviceOut = stdout;
            log?.primeServiceShow?.(unit, serviceOut);

            const t = this.parseShow(timerOut);
            const s = this.parseShow(serviceOut);

            const source = pickStatusSource(t, s);
            let statusText = await this.parseTaskStatus(source, unit, log, ti);

            const lastRunUs = pickLastRunUSec(t.lastTriggerUSec, s.serviceExitUSec, s.serviceStartUSec);
            const nextRunUs = t.nextElapseUSec || 0;
            let lastRunMs = this.usToMs(Number(lastRunUs));
            let persistedOutcome = '';

            // Fallback: read persisted .lastrun file if systemd cleared its timestamps
            if (!lastRunMs) {
                const persisted = await readPersistedLastRun();
                lastRunMs = persisted.ms;
                persistedOutcome = persisted.outcome;
            }

            // If systemd reports "Inactive (Disabled)" but the marker proves the task
            // ran, show the marker's outcome. This handles systemd clearing ExecMain
            // timestamps after reset-failed, on Type=notify exit, and across reboots.
            statusText = applyPersistedOutcome(String(statusText || ''), lastRunMs, persistedOutcome, s.result);

            return {
                unit,
                statusText: String(statusText || '—'),
                lastRunMs,
                nextRunMs: this.usToMs(nextRunUs),
            };
        } catch (e) {
            console.warn(`getDisplayMeta(service ${unit}) failed:`, errorString(e));
            // Even on error, try persisted lastrun
            const fallback = await readPersistedLastRun();
            return { unit, statusText: '—', lastRunMs: fallback.ms };
        }
    }

    /**
     * Bulk-fetch display metadata for many tasks in minimal systemctl calls.
     * Instead of N separate `systemctl show` invocations (which overwhelms
     * cockpit at scale), this batches all timer units into one call and all
     * service units into another, then parses the multi-unit output.
     *
     * `systemctl show unit1 unit2 ... unitN` separates each unit's properties
     * with a blank line.
     */
    async getBulkDisplayMeta(tasks: TaskInstanceType[]): Promise<Map<string, {
        unit: string;
        statusText: string;
        lastRunMs: number;
        nextRunMs?: number;
    }>> {
        await this.ensureBackend();

        const results = new Map<string, { unit: string; statusText: string; lastRunMs: number; nextRunMs?: number }>();
        if (!tasks.length) return results;

        // Build unit names for all tasks
        const unitNames: string[] = [];
        const taskByUnit = new Map<string, TaskInstanceType>();
        for (const t of tasks) {
            const unit = await this.unitNameFor(t);
            unitNames.push(unit);
            taskByUnit.set(unit, t);
        }

        // Batch into chunks to avoid exceeding argv limits (~200KB on Linux)
        // Each unit name is ~60 chars, so 250 units ≈ 15KB — well within limits.
        // But for safety with very large sets, chunk at 200 units.
        const CHUNK_SIZE = 200;
        const timerProps = 'LoadState,ActiveState,SubState,Result,LastTriggerUSec,NextElapseUSecRealtime,MergedUnit';
        const serviceProps = 'LoadState,ActiveState,SubState,Result,ActiveEnterTimestampUSec,ActiveEnterTimestamp,ExecMainStartTimestampUSec,ExecMainStartTimestamp,ExecMainExitTimestampUSec,ExecMainExitTimestamp,InactiveEnterTimestampUSec,InactiveEnterTimestamp,InactiveExitTimestamp,StartLimitBurst,NRestarts,MergedUnit,ExecMainStatus,InvocationID';

        // Parse multi-unit `systemctl show` output — units separated by blank lines
        const parseMultiShow = (raw: string): string[] => {
            // Split on double-newline (blank line between units)
            return raw.split(/\n\n+/).filter(block => block.trim());
        };

        for (let i = 0; i < unitNames.length; i += CHUNK_SIZE) {
            const chunk = unitNames.slice(i, i + CHUNK_SIZE);

            // --- Timer query (one call for all timers in this chunk) ---
            const timerUnits = chunk.map(u => `${u}.timer`);
            let timerBlocks: string[] = [];
            try {
                const { stdout, exitStatus } = await runCommand(
                    ['systemctl', 'show', '--no-pager', '--property', timerProps, ...timerUnits],
                    { superuser: 'try' }
                );
                if (exitStatus === 0 && stdout) {
                    timerBlocks = parseMultiShow(stdout);
                }
            } catch (e) {
                // If the bulk call itself fails (too many units / cockpit limit),
                // timerBlocks stays empty and we proceed with service-only data
                console.warn('getBulkDisplayMeta: bulk timer query failed:', errorString(e));
            }

            // --- Service query (one call for all services in this chunk) ---
            const serviceUnits = chunk.map(u => `${u}.service`);
            let serviceBlocks: string[] = [];
            try {
                const { stdout, exitStatus } = await runCommand(
                    ['systemctl', 'show', '--no-pager', '--property', serviceProps, ...serviceUnits],
                    { superuser: 'try' }
                );
                if (exitStatus === 0 && stdout) {
                    serviceBlocks = parseMultiShow(stdout);
                }
            } catch (e) {
                console.warn('getBulkDisplayMeta: bulk service query failed:', errorString(e));
            }

            // --- Persisted .lastrun files (one call for the whole chunk) ---
            // `tail -v` prints a `==> <path> <==` header per file, so a single
            // spawn replaces one `cat` per task.
            const lastRunByUnit = new Map<string, { ms: number; outcome: string }>();
            try {
                const paths = chunk.map(u => `/etc/systemd/system/${u}.lastrun`);
                const { stdout } = await execCommand(
                    ['tail', '-v', '-n', '1', ...paths],
                    { superuser: 'try' },
                    false
                );
                let currentUnit = '';
                for (const line of (stdout || '').split('\n')) {
                    const header = line.match(/^==>\s+(.*?)\s+<==$/);
                    if (header) {
                        currentUnit = header[1].replace(/^\/etc\/systemd\/system\//, '').replace(/\.lastrun$/, '');
                        continue;
                    }
                    if (!currentUnit) continue;
                    const marker = parseLastRunMarker(line);
                    if (marker.ms) lastRunByUnit.set(currentUnit, marker);
                }
            } catch { /* missing .lastrun files are expected */ }

            // --- Assemble results for each unit in this chunk ---
            const log = new TaskExecutionLog([]);
            for (let j = 0; j < chunk.length; j++) {
                const unit = chunk[j];
                const ti = taskByUnit.get(unit)!;
                const timerOut = timerBlocks[j] || '';
                const serviceOut = serviceBlocks[j] || '';
                log?.primeServiceShow?.(unit, serviceOut);

                const t = this.parseShow(timerOut);
                const s = this.parseShow(serviceOut);

                const preferTimer = !!ti?.schedule?.enabled;

                // Same logic as getDisplayMeta's pickStatusSource
                let source: string;
                if (s.active === 'deactivating') source = serviceOut;
                else if (s.active === 'active' && s.sub === 'running') source = serviceOut;
                else if (s.active === 'failed' || s.sub === 'failed') source = serviceOut;
                else if (s.active === 'activating' && s.sub === 'auto-restart') source = serviceOut;
                else if (s.result && s.result !== 'success' && s.result !== '') source = serviceOut;
                else source = preferTimer ? timerOut : serviceOut;

                let statusText: string;
                try {
                    const parsed = await this.parseTaskStatus(source, unit, log, ti);
                    statusText = String(parsed || '—');
                } catch {
                    statusText = '—';
                }

                const lastRunUs = pickLastRunUSec(t.lastTriggerUSec, s.serviceExitUSec, s.serviceStartUSec);
                const nextRunUs = t.nextElapseUSec || 0;
                let lastRunMs = this.usToMs(Number(lastRunUs));
                let persistedOutcome = '';

                // Fallback: read persisted .lastrun file (only if no timestamp from systemd)
                if (!lastRunMs) {
                    const persisted = lastRunByUnit.get(unit);
                    lastRunMs = persisted?.ms ?? 0;
                    persistedOutcome = persisted?.outcome ?? '';
                }

                if (statusText === 'Inactive (Disabled)' && lastRunMs) {
                    if (persistedOutcome === 'failed') statusText = 'Failed';
                    else if (persistedOutcome === 'success' || s.result === 'success') statusText = 'Completed';
                }

                const id = (ti as any).id ?? (ti as any).uuid ?? ti.name;
                results.set(String(id), { unit, statusText, lastRunMs, nextRunMs: this.usToMs(Number(nextRunUs)) });
            }
        }

        return results;
    }

    formatLocal(ms?: number): string {
        if (!ms) return '—';
        const d = new Date(ms);

        // Weekday (short) in current locale
        const weekday = new Intl.DateTimeFormat(undefined, { weekday: 'short' }).format(d);

        // Get a real tz abbreviation (ADT/EDT/etc), falling back from long name
        const tzShort = (() => {
            // Try Intl short first (force en-US to improve chances of getting an acronym)
            const parts = new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' }).formatToParts(d);
            let v = parts.find(p => p.type === 'timeZoneName')?.value ?? '';

            // Fallback if it's just "GMT-3" or empty: build acronym from "(Atlantic Daylight Time)"
            if (/^GMT[+-]/i.test(v) || v === '') {
                const m = d.toString().match(/\(([^)]+)\)$/); // "... (Atlantic Daylight Time)"
                if (m && m[1]) {
                    const abbr = m[1].split(/\s+/).map(w => w[0]).join('');
                    if (abbr && abbr.length <= 5) v = abbr; // ADT, EDT, AST, PST, etc.
                }
            }
            return v;
        })();

        const y = d.getFullYear();
        const mo = String(d.getMonth() + 1).padStart(2, '0');
        const da = String(d.getDate()).padStart(2, '0');
        const hh = String(d.getHours()).padStart(2, '0');
        const mm = String(d.getMinutes()).padStart(2, '0');
        const ss = String(d.getSeconds()).padStart(2, '0');

        return `${weekday} ${y}-${mo}-${da} ${hh}:${mm}:${ss}${tzShort ? ' ' + tzShort : ''}`;
    }

    private normalizeTemplateKey(x: any): string {
        const s = String(x ?? '').trim();
        if (!s) return s;
        // accept exact matches
        const known = new Set([
            'ZfsReplicationTask',
            'AutomatedSnapshotTask',
            'RsyncTask',
            'ScrubTask',
            'SmartTest',
            'CloudSyncTask',
            'CustomTask',
        ]);
        if (known.has(s)) return s;

        // tolerate case/underscore/space variations
        const key = s.replace(/[\s_-]+/g, '').toLowerCase();
        const map: Record<string, string> = {
            zfsreplicationtask: 'ZfsReplicationTask',
            automatedsnapshottask: 'AutomatedSnapshotTask',
            rsynctask: 'RsyncTask',
            scrubtask: 'ScrubTask',
            smarttest: 'SmartTest',
            cloudsynctask: 'CloudSyncTask',
            customtask: 'CustomTask',
        };
        return map[key] ?? s;
    }

    private resolveTemplate(templateName: string) {
        switch (templateName) {
            case 'ZfsReplicationTask': return new ZFSReplicationTaskTemplate();
            case 'AutomatedSnapshotTask': return new AutomatedSnapshotTaskTemplate();
            case 'RsyncTask': return new RsyncTaskTemplate();
            case 'ScrubTask': return new ScrubTaskTemplate();
            case 'SmartTest': return new SmartTestTemplate();
            case 'CloudSyncTask': return new CloudSyncTaskTemplate();
            case 'CustomTask': return new CustomTaskTemplate();
            default: throw new Error(`Unknown template: ${templateName}`);
        }
    }

    private toPlain<T>(x: T): T {
        return JSON.parse(JSON.stringify(x));
    }

    private async isAdminUser(): Promise<boolean> {
        const u = await (window as any).cockpit.user();
        return u?.id === 0 || (u?.groups || []).some((g: string) => g === 'wheel' || g === 'sudo' || g === 'admin');
    }

    private assertSafeTaskName(name: string): string {
        const trimmed = String(name ?? '').trim();
        if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(trimmed) || trimmed.includes('..')) {
            throw new Error(`Invalid task name: ${JSON.stringify(name)}`);
        }
        return trimmed;
    }

    private serializeEnvObject(envObj: Record<string, any>): string {
        const lines: string[] = [];
        for (const [key, rawValue] of Object.entries(envObj)) {
            if (rawValue === '' || rawValue === 0 || rawValue === undefined || rawValue === null) continue;
            if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
                throw new Error(`Invalid environment variable name: ${key}`);
            }
            const value = String(rawValue);
            if (/[\r\n\0]/.test(value)) {
                throw new Error(`Invalid control character in environment variable "${key}"`);
            }
            lines.push(`${key}=${value}`);
        }
        return lines.join('\n');
    }

    // Pre-checks imported parameters before any files are written. A multiline Custom Task
    // command is exempt because registerTaskInstance moves it into a managed script file and
    // clears it from the env; the final env is validated again there.
    private assertImportableEnv(templateKey: string, params: Record<string, any>): void {
        const env = { ...params };
        const command = env['customTaskConfig_command'];
        if (templateKey === 'CustomTask' && typeof command === 'string'
            && command.includes('\n') && !command.includes('\0')) {
            delete env['customTaskConfig_command'];
        }
        this.serializeEnvObject(env);
    }


    private setScope(inst: TaskInstance, scope: 'user' | 'system') {
        (inst as any).scope = scope; // typed thanks to augmentation, harmless otherwise
    }

    private safeBuildParamNode(schema: ParameterNode, params: Record<string, any>): ParameterNode {
        try {
            return this.createParameterNodeFromSchema(schema, params);
        } catch (e) {
            console.warn('Parameter schema hydration failed, falling back to loose node:', e);
            return this.createLooseNodeFromFlatParams(params);
        }
    }

    private createLooseNodeFromFlatParams(params: Record<string, any>): ParameterNode {
        const root = new ParameterNode('Parameters', 'root');
        const boolRe = /^(true|false)$/i;
        for (const [k, v] of Object.entries(params)) {
            const s = String(v ?? '');
            if (boolRe.test(s)) {
                const p = new BoolParameter(k, k);
                p.value = /^true$/i.test(s);
                root.addChild(p);
            } else if (/^-?\d+$/.test(s)) {
                const p = new IntParameter(k, k);
                p.value = parseInt(s, 10);
                root.addChild(p);
            } else {
                const p = new StringParameter(k, k);
                p.value = s;
                root.addChild(p);
            }
        }
        return root;
    }

    private async desiredScopeFor(inst: TaskInstanceType, forCreate = false): Promise<'user' | 'system' | 'auto'> {
        const explicit = (inst as any).scope;
        if (explicit === 'user' || explicit === 'system') return explicit;

        // For creates (no prior unit), be conservative
        if (forCreate) return (await this.isAdminUser()) ? 'auto' : 'user';

        // For updates, try to detect current scope via daemon
        try {
            const st: any = await daemon.getStatus(this.normalizeTemplateKey(inst.template.name), inst.name);
            const s = String(st?.scope || '');
            if (s === 'user' || s === 'system') return s as any;
        } catch {
            /* ignore */
        }
        return (await this.isAdminUser()) ? 'auto' : 'user';
    }

    // Read a file if it exists; otherwise return ''
    private async readMaybe(path: string): Promise<string> {
        try { return await this.readTextRoot(path); } catch { return ''; }
    }

    // Try a list of paths and return the first non-empty
    private async readFirst(paths: string[]): Promise<string> {
        for (const p of paths) {
            const txt = await this.readMaybe(p);
            if (txt) return txt;
        }
        return '';
    }
   
    async loadTaskInstances() {
        await this.ensureBackend();
        this.taskInstances.splice(0, this.taskInstances.length);

        const coerceTemplateName = (tpl: any): string => {
            if (typeof tpl === 'string') return tpl;
            if (tpl && typeof tpl === 'object') return String(tpl.name || tpl.type || '');
            const output = String(tpl ?? '');
            return output;
        };

        const safeParseItems = (raw: any): any[] => {
            if (Array.isArray(raw)) return raw;
            let result = [];
            try { result = JSON.parse(String(raw || '[]')); } catch { result = []; }
            return result;
        };

        if (this.isDaemon()) {
            try {
                const { id: uid, name: username } = await (window as any).cockpit.user();

                const items = this.parseListTasks(await daemon.listTasks('user'));
                console.log('[sched] daemon user items:', items.length, items);

                for (const t of items) {
                    try {
                        if (!t?.name || !t?.template) continue;

                        const templateKey = this.normalizeTemplateKey(
                            typeof t.template === 'string' ? t.template : String(t.template?.name || t.template?.type || '')
                        );

                        console.log('[Scheduler -> loadTaskInstances]: templateKey', templateKey);
                        const tpl = this.resolveTemplate(templateKey);

                        console.log('[Scheduler -> loadTaskInstances]: tpl', tpl);

                        // Unit from daemon if present; otherwise derive
                        const unit = String(t.unit || await this.unitNameFromParts(templateKey, t.name, 'user'));
                        console.log('[Scheduler -> loadTaskInstances]: unit', unit);
                       
                        const schedObj = (t.schedule ?? { enabled: false, intervals: [] });
                        const notes = (t.notes ?? '');

                        const intervals = Array.isArray(schedObj.intervals)
                            ? schedObj.intervals.map((i: any) => new TaskScheduleInterval(i))
                            : [];
                        const schedule = new TaskSchedule(!!schedObj.enabled, intervals, !!schedObj.runOnBoot);

                        const paramNode = this.safeBuildParamNode(tpl.parameterSchema, t.params ?? t.parameters ?? {});

                        // Migrate old task-level env retention into per-interval retention
                        let needsResave = false;
                        if (templateKey === 'ZfsReplicationTask' || templateKey === 'AutomatedSnapshotTask') {
                            needsResave = this.migrateEnvRetentionToIntervals(templateKey, t.params ?? t.parameters ?? {}, schedule);
                        }

                        const inst = new TaskInstance(t.name, tpl, paramNode, schedule, notes);
                        (inst as any)._templateKey = templateKey;
                        this.setScope(inst, t.scope === 'system' ? 'system' : 'user'); // keep explicit

                        console.log('[sched] backend =', this.backend);
                        console.log('[sched] pushing TaskInstance:', t.name, templateKey, schedObj?.enabled);

                        this.taskInstances.push(inst);

                        // Auto re-save to strip old retention keys from env
                        if (needsResave) {
                            try {
                                console.log(`[migration] Re-saving daemon user task "${t.name}" to remove old retention env keys`);
                                await this.updateTaskInstance(inst);
                            } catch (e) {
                                console.warn(`[migration] Failed to re-save daemon user task "${t.name}":`, e);
                            }
                        }
                    } catch (e) {
                        console.warn('skip bad daemon task record:', e, t);
                    }
                }
            } catch (e) {
                console.warn('ListTasks(user) failed:', e);
            }

            // --- SYSTEM tasks (ADMIN ONLY): merge daemon + python, dedupe (prefer daemon)
            try {
                if (await this.isAdminUser()) {
                    const seenSys = new Set<string>();
                    const keyOf = (tpl: string, name: string) =>
                        `${this.normalizeTemplateKey(tpl)}:${name}`;

                    // 1) From daemon
                    try {
                        const rawSys = await daemon.listTasks('system');
                        const dItems = this.parseListTasks(rawSys);

                        for (const t of dItems) {
                            try {
                                if (!t?.name || !t?.template) continue;
                                const templateKey = this.normalizeTemplateKey(String(t.template));
                                const tpl = this.resolveTemplate(templateKey);

                                const intervals = (t.schedule?.intervals || []).map((i: any) => new TaskScheduleInterval(i));
                                const schedule = new TaskSchedule(!!t.schedule?.enabled, intervals, !!t.schedule?.runOnBoot);

                                const params = t.params ?? t.parameters ?? {};
                                const paramNode = this.safeBuildParamNode(tpl.parameterSchema, params);

                                // Migrate old task-level env retention into per-interval retention
                                let needsResave = false;
                                if (templateKey === 'ZfsReplicationTask' || templateKey === 'AutomatedSnapshotTask') {
                                    needsResave = this.migrateEnvRetentionToIntervals(templateKey, params, schedule);
                                }

                                const inst = new TaskInstance(t.name, tpl, paramNode, schedule, t.notes || '');
                                (inst as any)._templateKey = templateKey;
                                this.setScope(inst, 'system');

                                this.taskInstances.push(inst);
                                seenSys.add(keyOf(templateKey, t.name));

                                // Auto re-save to strip old retention keys from env
                                if (needsResave) {
                                    try {
                                        console.log(`[migration] Re-saving daemon system task "${t.name}" to remove old retention env keys`);
                                        await this.updateTaskInstance(inst);
                                    } catch (e) {
                                        console.warn(`[migration] Failed to re-save daemon system task "${t.name}":`, e);
                                    }
                                }
                            } catch (e) {
                                console.warn('skip bad daemon system record:', e);
                            }
                        }
                    } catch (e) {
                        console.warn('daemon.listTasks(system) failed:', e);
                    }
                }
            } catch (e) {
                console.warn('system task discovery (admin gate) failed:', e);
            }
            return;
        }

        // --- LEGACY backend ⇒ system tasks only
        try {
            const { stdout } = await runCommand(
                ['/usr/bin/env', 'python3', '-c', get_tasks_script],
                { superuser: 'try' }
            );
            const systemTasksData = safeParseItems(stdout);

            for (const task of systemTasksData) {
                try {
                    if (!task?.name || !task?.template) continue;

                    const templateKey = this.normalizeTemplateKey(coerceTemplateName(task.template));
                    const tpl = this.resolveTemplate(templateKey);

                    const paramNode = this.createParameterNodeFromSchema(tpl.parameterSchema, task.parameters || {});
                    const intervals = (task.schedule?.intervals || []).map((i: any) => new TaskScheduleInterval(i));
                    const schedule = new TaskSchedule(!!task.schedule?.enabled, intervals, !!task.schedule?.runOnBoot);

                    // Migrate old task-level env retention into per-interval retention
                    let needsResave = false;
                    if (templateKey === 'ZfsReplicationTask' || templateKey === 'AutomatedSnapshotTask') {
                        needsResave = this.migrateEnvRetentionToIntervals(templateKey, task.parameters || {}, schedule);
                    }

                    const inst = new TaskInstance(task.name, tpl, paramNode, schedule, task.notes || '');
                    (inst as any)._templateKey = templateKey;
                    this.setScope(inst, 'system');
                    this.taskInstances.push(inst);

                    // Auto re-save to strip old retention keys from env file
                    if (needsResave) {
                        try {
                            console.log(`[migration] Re-saving task "${task.name}" to remove old retention env keys`);
                            await this.updateTaskInstance(inst);
                        } catch (e) {
                            console.warn(`[migration] Failed to re-save task "${task.name}":`, e);
                        }
                    }
                } catch (e) {
                    console.warn('skip bad legacy task record:', e);
                }
            }
        } catch (e) {
            console.error(errorString(e));
        }
    }


    // Main function to create a ParameterNode from JSON parameters based on a schema
    createParameterNodeFromSchema(schema: ParameterNode, parameters: any): ParameterNode {
        function cloneSchema(node: ParameterNode): ParameterNode {
            let newNode: ParameterNode;

            if (node instanceof StringParameter) {
                newNode = new StringParameter(node.label, node.key, node.value);
            } else if (node instanceof IntParameter) {
                newNode = new IntParameter(node.label, node.key, node.value);
            } else if (node instanceof BoolParameter) {
                newNode = new BoolParameter(node.label, node.key, node.value);
            } else if (node instanceof SelectionParameter) {
                newNode = new SelectionParameter(node.label, node.key, node.value, node.options);
            } else {
                newNode = new ParameterNode(node.label, node.key);
            }

            node.children.forEach(child => {
                newNode.addChild(cloneSchema(child));
            });

            return newNode;
        }

        const parameterRoot = cloneSchema(schema);

        function assignValues(node: ParameterNode, prefix = ''): void {
            const currentPrefix = prefix ? prefix + '_' : '';
            const fullKey = currentPrefix + node.key;
            if (parameters.hasOwnProperty(fullKey)) {
                let value = parameters[fullKey];
                if (node instanceof StringParameter || node instanceof SelectionParameter) {
                    node.value = value;
                } else if (node instanceof IntParameter) {
                    node.value = parseInt(value);
                } else if (node instanceof BoolParameter) {
                    node.value = value === 'true';
                }
            }
            node.children.forEach(child => assignValues(child, fullKey));
        }

        assignValues(parameterRoot);
        return parameterRoot;
    }


    parseEnvKeyValues(envKeyValues: string[], templateName: string) {
        let envObject = envKeyValues.reduce((acc, curr) => {
            const [key, ...rest] = curr.split('=');
            const value = rest.join('=');
            acc[key] = value;
            return acc;
        }, {} as Record<string, string|number>);


        function formatEnvOption(envObject, key, emptyValue = '', excludeValues = [0, '0', "''"], resetKeys: string[] = []) {
            if (envObject[key] && !excludeValues.includes(envObject[key])) {
                envObject[key] = `${envObject[key]}`;
            } else {
                envObject[key] = emptyValue;
                resetKeys.forEach(resetKey => envObject[resetKey] = emptyValue);
            }
        }

        switch (templateName) {
            case 'ZfsReplicationTask':
                if (envObject['zfsRepConfig_sendOptions_raw_flag'] === 'true') {
                    envObject['zfsRepConfig_sendOptions_compressed_flag'] = '';
                } else if (envObject['zfsRepConfig_sendOptions_compressed_flag'] === 'true') {
                    envObject['zfsRepConfig_sendOptions_raw_flag'] = '';
                }
                // Remove legacy env-level retention keys (now stored per-interval in schedule JSON)
                delete envObject['zfsRepConfig_snapshotRetention_source_retentionTime'];
                delete envObject['zfsRepConfig_snapshotRetention_source_retentionUnit'];
                delete envObject['zfsRepConfig_snapshotRetention_destination_retentionTime'];
                delete envObject['zfsRepConfig_snapshotRetention_destination_retentionUnit'];
                break;

            case 'AutomatedSnapshotTask':
                // Remove legacy env-level retention keys (now stored per-interval in schedule JSON)
                delete envObject['autoSnapConfig_snapshotRetention_retentionTime'];
                delete envObject['autoSnapConfig_snapshotRetention_retentionUnit'];
                break;

            case 'RsyncTask':
                if (!envObject['rsyncConfig_target_info_host']) {
                    envObject['rsyncConfig_target_info_host'] = '';
                    envObject['rsyncConfig_target_info_port'] = '';
                    envObject['rsyncConfig_target_info_user'] = '';
                }
                formatEnvOption(envObject, 'rsyncConfig_rsyncOptions_log_file_path');
                formatEnvOption(envObject, 'rsyncConfig_rsyncOptions_bandwidth_limit_kbps');
                formatEnvOption(envObject, 'rsyncConfig_rsyncOptions_include_pattern');
                formatEnvOption(envObject, 'rsyncConfig_rsyncOptions_exclude_pattern');
                formatEnvOption(envObject, 'rsyncConfig_rsyncOptions_custom_args');
                break;

            case 'CloudSyncTask':
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_log_file_path');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_bandwidth_limit_kbps');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_include_pattern');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_exclude_pattern');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_custom_args');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_transfers');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_stats_interval');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_stall_timeout_seconds', '', ["''"]);
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_max_transfer_size', '', [0, '0', "''"], ['cloudSyncConfig_rcloneOptions_max_transfer_size_unit']);
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_include_from_path');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_exclude_from_path');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_multithread_chunk_size', '', [0, '0', "''"], ['cloudSyncConfig_rcloneOptions_multithread_chunk_size_unit']);
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_multithread_cutoff', '', [0, '0', "''"], ['cloudSyncConfig_rcloneOptions_multithread_cutoff_unit']);
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_multithread_streams');
                formatEnvOption(envObject, 'cloudSyncConfig_rcloneOptions_multithread_write_buffer_size', '', [0, '0', "''"], ['cloudSyncConfig_rcloneOptions_multithread_write_buffer_size_unit']);
                break;

            default:
                break;
        }
        return envObject;
    }


    getScriptFromTemplateName(templateName: string) {
        switch (templateName) {
            case 'ZfsReplicationTask':
                return 'replication-script';
            case 'AutomatedSnapshotTask':
                return 'autosnap-script';
            case 'RsyncTask':
                return 'rsync-script';
            case 'SmartTest':
                return 'smart-test-script';
            case 'ScrubTask':
                return 'scrub-script';  
            case 'CloudSyncTask':
                return 'cloudsync-script';
            default:
                console.error('no script provided');
                break;
        }
    }

    /**
     * Export all task configurations as a JSON blob for backup.
     */
    async exportTasks(): Promise<string> {
        await this.ensureBackend();
        const exported: any[] = [];

        for (const ti of this.taskInstances) {
            const templateName = this.normalizeTemplateKey(ti.template.name);
            const envKeyValues = ti.parameters.asEnvKeyValues();
            const envObject = this.parseEnvKeyValues(envKeyValues, templateName);

            // For custom tasks with user scripts, include the script body
            let userScriptBody = '';
            if (templateName === 'CustomTask') {
                const filePath = envObject['customTaskConfig_filePath'];
                if (typeof filePath === 'string' && filePath.includes('/user_scripts/')) {
                    try {
                        const { stdout } = await runCommand(['cat', filePath], { superuser: 'try' });
                        userScriptBody = stdout;
                    } catch { /* ignore */ }
                }
            }

            exported.push({
                name: ti.name,
                template: templateName,
                parameters: envObject,
                schedule: this.toPlain(ti.schedule),
                notes: ti.notes || '',
                userScriptBody,
            });
        }

        return JSON.stringify({ version: 1, exportDate: new Date().toISOString(), tasks: exported }, null, 2);
    }

    /**
     * Compare an imported task's config against an existing task instance.
     * Returns true if template, parameters, schedule, and notes all match.
     */
    private importedConfigMatchesExisting(existing: TaskInstance, imported: any): boolean {
        try {
            const existingTemplate = this.normalizeTemplateKey(existing.template.name);
            const importedTemplate = this.normalizeTemplateKey(imported.template);
            if (existingTemplate !== importedTemplate) return false;

            const existingEnv = this.parseEnvKeyValues(existing.parameters.asEnvKeyValues(), existingTemplate);
            const importedParams = imported.parameters || {};

            // Compare parameter values (ignore taskName which is always set)
            const allKeys = new Set([...Object.keys(existingEnv), ...Object.keys(importedParams)]);
            allKeys.delete('taskName');
            for (const key of allKeys) {
                if (String(existingEnv[key] ?? '') !== String(importedParams[key] ?? '')) return false;
            }

            return true;
        } catch {
            return false;
        }
    }

    /**
     * Generate a unique name by appending _imported, _imported_2, etc.
     */
    private generateUniqueName(baseName: string, existingNames: Set<string>): string {
        let candidate = `${baseName}_imported`;
        if (!existingNames.has(candidate)) return candidate;
        let counter = 2;
        while (existingNames.has(`${baseName}_imported_${counter}`)) {
            counter++;
        }
        return `${baseName}_imported_${counter}`;
    }

    /**
     * Import tasks from a JSON backup blob.
     * - If name doesn't exist: import as-is.
     * - If name exists and config is identical: skip.
     * - If name exists but config differs: import with a renamed name.
     * Returns { imported: string[], skipped: string[], renamed: string[], errors: string[] }
     */
    async importTasks(jsonString: string): Promise<{ imported: string[]; skipped: string[]; renamed: string[]; errors: string[] }> {
        await this.ensureBackend();
        const result = { imported: [] as string[], skipped: [] as string[], renamed: [] as string[], errors: [] as string[] };

        let data: any;
        try {
            data = JSON.parse(jsonString);
        } catch {
            result.errors.push('Invalid JSON file.');
            return result;
        }

        const tasks = data?.tasks;
        if (!Array.isArray(tasks)) {
            result.errors.push('No tasks array found in backup file.');
            return result;
        }

        const existingNames = new Set(this.taskInstances.map(t => t.name));

        for (const t of tasks) {
            try {
                if (!t?.name || !t?.template) {
                    result.errors.push(`Skipped invalid entry (missing name or template).`);
                    continue;
                }

                let finalName = this.assertSafeTaskName(t.name);

                if (existingNames.has(finalName)) {
                    // Name collision — check if config is identical
                    const existingTask = this.taskInstances.find(ti => ti.name === finalName);
                    if (existingTask && this.importedConfigMatchesExisting(existingTask, t)) {
                        result.skipped.push(finalName);
                        continue;
                    }
                    // Config differs — rename
                    finalName = this.assertSafeTaskName(this.generateUniqueName(finalName, existingNames));
                    result.renamed.push(`${t.name} → ${finalName}`);
                }

                const templateKey = this.normalizeTemplateKey(t.template);
                const tpl = this.resolveTemplate(templateKey);
                this.assertImportableEnv(templateKey, t.parameters || {});
                const paramNode = this.safeBuildParamNode(tpl.parameterSchema, t.parameters || {});

                const intervals = (t.schedule?.intervals || []).map((i: any) => new TaskScheduleInterval(i));
                const schedule = new TaskSchedule(!!t.schedule?.enabled, intervals, !!t.schedule?.runOnBoot);

                const inst = new TaskInstance(finalName, tpl, paramNode, schedule, t.notes || '');

                // Handle multi-line user scripts
                if (templateKey === 'CustomTask' && t.userScriptBody) {
                    const scriptDir = '/opt/45drives/houston/scheduler/user_scripts';
                    const scriptFilePath = `${scriptDir}/${finalName}.sh`;
                    await runCommand(['mkdir', '-p', scriptDir], { superuser: 'try' });
                    const scriptFile = new File(server, scriptFilePath);
                    await unwrap(scriptFile.write(t.userScriptBody, { superuser: 'try' }));
                    await runCommand(['chmod', '+x', scriptFilePath], { superuser: 'try' });
                }

                await this.registerTaskInstance(inst);
                result.imported.push(finalName);
                existingNames.add(finalName);
            } catch (e) {
                result.errors.push(`${t.name}: ${errorString(e)}`);
            }
        }

        return result;
    }

    async registerTaskInstance(taskInstance: TaskInstance) {
        await this.ensureBackend();
        const safeName = this.assertSafeTaskName(taskInstance.name);
        taskInstance.name = safeName;
        // generate env file with key/value pairs (Task Parameters)
        const envKeyValues = taskInstance.parameters.asEnvKeyValues();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);
        let scriptPath = '';
        const envObject = this.parseEnvKeyValues(envKeyValues, templateName);
        envObject['taskName'] = safeName;

        if (templateName === 'CustomTask') {
            const children = taskInstance.parameters?.children;
            const pathParam = children?.find((child: any) => child.key === 'filePath');
            const commandParam = children?.find((child: any) => child.key === 'command');
            const scriptsParam = children?.find((child: any) => child.key === 'scripts');
            const execModeParam = children?.find((child: any) => child.key === 'executionMode');
            const commandValue = commandParam?.value || '';
            const scriptsValue = scriptsParam?.value || '';
            const execModeValue = execModeParam?.value || 'sequential';

            // Multi-script mode: scripts is a JSON array of entries
            if (scriptsValue) {
                const scriptDir = '/opt/45drives/houston/scheduler/user_scripts';
                await runCommand(['mkdir', '-p', scriptDir], { superuser: 'try' });

                let scripts: any[];
                try {
                    scripts = JSON.parse(scriptsValue);
                } catch { scripts = []; }

                // Process each script entry: write multi-line scripts to files
                const processedScripts: any[] = [];
                for (let i = 0; i < scripts.length; i++) {
                    const entry = scripts[i];
                    const content = (entry.command || '').trim();
                    const fp = (entry.filePath || '').trim();

                    if (fp) {
                        // External file path — use directly
                        processedScripts.push({ filePath: fp });
                    } else if (content.includes('\n')) {
                        // Multi-line: write to a script file
                        const scriptFilePath = `${scriptDir}/${taskInstance.name}_${i}.sh`;
                        let scriptContent = content;
                        if (!scriptContent.startsWith('#!')) {
                            scriptContent = '#!/bin/bash\n' + scriptContent;
                        }
                        const scriptFile = new File(server, scriptFilePath);
                        await unwrap(scriptFile.write(scriptContent, { superuser: 'try' }));
                        await runCommand(['chmod', '+x', scriptFilePath], { superuser: 'try' });
                        processedScripts.push({ filePath: scriptFilePath });
                    } else if (content) {
                        // Single-line command
                        processedScripts.push({ command: `/bin/bash -c "${content.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"` });
                    }
                }

                envObject['customTaskConfig_scripts'] = JSON.stringify(processedScripts);
                envObject['customTaskConfig_executionMode'] = execModeValue;
                // Clear legacy single-command fields
                envObject['customTaskConfig_filePath'] = '';
                envObject['customTaskConfig_filePath_flag'] = 'false';
                envObject['customTaskConfig_command'] = '';
                envObject['customTaskConfig_command_flag'] = 'false';
                // In multi-script mode, ExecStart just invokes the wrapper with no args
                // (the wrapper reads scripts from env)
                scriptPath = '/opt/45drives/houston/scheduler/scripts/run-custom-task.py';
            } else if (commandValue && commandValue.includes('\n')) {
                // Legacy single multi-line script: write to a file and point filePath at it
                const scriptDir = '/opt/45drives/houston/scheduler/user_scripts';
                const scriptFilePath = `${scriptDir}/${taskInstance.name}.sh`;

                // Ensure directory exists
                await runCommand(['mkdir', '-p', scriptDir], { superuser: 'try' });

                // Prepend shebang if not present
                let scriptContent = commandValue;
                if (!scriptContent.startsWith('#!')) {
                    scriptContent = '#!/bin/bash\n' + scriptContent;
                }

                // Write script file
                const scriptFile = new File(server, scriptFilePath);
                await unwrap(scriptFile.write(scriptContent, { superuser: 'try' }));
                await runCommand(['chmod', '+x', scriptFilePath], { superuser: 'try' });

                // Override env to use the script file
                envObject['customTaskConfig_filePath'] = scriptFilePath;
                envObject['customTaskConfig_filePath_flag'] = 'true';
                envObject['customTaskConfig_command'] = '';
                envObject['customTaskConfig_command_flag'] = 'false';
                scriptPath = scriptFilePath;
            } else {
                scriptPath = pathParam?.value || '/opt/45drives/houston/scheduler/scripts/undefined.py';
            }
        } else {
            const scriptFileName = this.getScriptFromTemplateName(templateName);
            scriptPath = `/opt/45drives/houston/scheduler/scripts/${scriptFileName}.py`;
        }

        // Validate the final env (after Custom Task script extraction) for both backends.
        this.serializeEnvObject(envObject);

        // === DAEMON path ===
        if (this.isDaemon()) {
            const scope = await this.desiredScopeFor(taskInstance, true);
            const scheduleForDbus = this.toPlain(taskInstance.schedule);
            await daemon.createTask(
                templateName,
                envObject,                          // pass the dict, not a text file
                scriptPath,
                scheduleForDbus,
                taskInstance.notes ?? '',
                scope
            );
            return; // stop here; no legacy file writes
        }

        // === LEGACY path  ===
        if (templateName === 'CloudSyncTask') {
            envObject['RCLONE_CONFIG'] = '/root/.config/rclone/rclone.conf';
            envObject['cloudSyncConfig_rclone_config_path'] = '/root/.config/rclone/rclone.conf';
        }

        // Convert back to envKeyValuesString (rejecting invalid keys and control characters)
        const envKeyValuesString = this.serializeEnvObject(envObject);

        const templateTimerPath = `/opt/45drives/houston/scheduler/templates/Schedule.timer`;
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const baseName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;
        const envFilePath = `/etc/systemd/system/${baseName}.env`;
        const jsonFilePath = `/etc/systemd/system/${baseName}.json`;
        const notesFilePath = `/etc/systemd/system/${baseName}.txt`;

        // Write env file (include scheduleJsonPath if task has intervals or runOnBoot)
        let envContentToWrite = envKeyValuesString;
        if (taskInstance.schedule.intervals.length > 0 || taskInstance.schedule.runOnBoot) {
            envContentToWrite += `\nscheduleJsonPath=${jsonFilePath}`;
        }
        const envFile = new File(server, envFilePath);
        await unwrap(envFile.write(envContentToWrite, { superuser: 'try' }));
        console.log('env file created and content written successfully');

        // Write notes file if needed
        if (taskInstance.notes !== '') {
            const notesFile = new File(server, notesFilePath);
            await unwrap(notesFile.write(taskInstance.notes ?? '', { superuser: 'try' }));
            console.log('notes file created and content written successfully');
        }

        // Always write schedule JSON if there are intervals or runOnBoot
        if (taskInstance.schedule.intervals.length > 0 || taskInstance.schedule.runOnBoot) {
            const jsonFile = new File(server, jsonFilePath);
            const jsonString = JSON.stringify(taskInstance.schedule, null, 2);
            await unwrap(jsonFile.write(jsonString, { superuser: 'try' }));
            
            // Validate the write succeeded
            const written = await unwrap(jsonFile.read());
            try {
                JSON.parse(String(written));
                console.log('json file created and content written successfully');
            } catch (e) {
                console.error('JSON validation failed after write:', e);
                throw new Error('Failed to write valid schedule JSON');
            }
        }

        if (taskInstance.schedule.intervals.length < 1) {
            // No schedule: standalone service
            console.log('No schedules found, parameter file generated.');
            await createStandaloneTask(templateName, scriptPath, envFilePath);
        } else {
            await createTaskFiles(templateName, scriptPath, envFilePath, templateTimerPath, jsonFilePath);

            // Enable and start the timer if the schedule is enabled.
            if (taskInstance.schedule.enabled) {
                await runCommand(['systemctl', 'enable', `${baseName}.timer`], { superuser: 'try' });
                await runCommand(['systemctl', 'start', `${baseName}.timer`], { superuser: 'try' });

                // Phase 2: inject OnBootSec=0s AFTER the timer is running.
                // Do NOT daemon-reload here — that would cause systemd to
                // immediately fire the timer (since boot time has already
                // passed). The on-disk change is picked up on next actual
                // system boot, which is the correct "run on boot" behavior.
                if (taskInstance.schedule.runOnBoot) {
                    const timerPath = `/etc/systemd/system/${baseName}.timer`;
                    const timerFile = new File(server, timerPath);
                    const currentContent = String(await unwrap(timerFile.read()));
                    if (!currentContent.includes('OnBootSec=')) {
                        const updatedContent = currentContent.replace('Persistent=false', 'OnBootSec=0s\nPersistent=false');
                        await unwrap(timerFile.replace(updatedContent, { superuser: 'try' }));
                    }
                }
            }
        }

    }

    async updateTaskInstance(taskInstance, opts?:{oldName?: string, oldTemplateName?: string}) {
        await this.ensureBackend();
        const safeName = this.assertSafeTaskName(taskInstance.name);
        taskInstance.name = safeName;
        //populate data from env file and then delete + recreate task files
        const envKeyValues = taskInstance.parameters.asEnvKeyValues();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        const envObject = this.parseEnvKeyValues(envKeyValues, templateName);
        envObject['taskName'] = safeName;

        let scriptPath: string;
        if (templateName === 'CustomTask') {
            const children = taskInstance.parameters?.children;
            const pathParam = children?.find((c: any) => c.key === 'filePath');
            const commandParam = children?.find((c: any) => c.key === 'command');
            const scriptsParam = children?.find((c: any) => c.key === 'scripts');
            const execModeParam = children?.find((c: any) => c.key === 'executionMode');
            const commandValue = commandParam?.value || '';
            const scriptsValue = scriptsParam?.value || '';
            const execModeValue = execModeParam?.value || 'sequential';

            // Multi-script mode
            if (scriptsValue) {
                const scriptDir = '/opt/45drives/houston/scheduler/user_scripts';
                await runCommand(['mkdir', '-p', scriptDir], { superuser: 'try' });

                let scripts: any[];
                try { scripts = JSON.parse(scriptsValue); } catch { scripts = []; }

                const processedScripts: any[] = [];
                for (let i = 0; i < scripts.length; i++) {
                    const entry = scripts[i];
                    const content = (entry.command || '').trim();
                    const fp = (entry.filePath || '').trim();

                    if (fp) {
                        processedScripts.push({ filePath: fp });
                    } else if (content.includes('\n')) {
                        const scriptFilePath = `${scriptDir}/${taskInstance.name}_${i}.sh`;
                        let scriptContent = content;
                        if (!scriptContent.startsWith('#!')) {
                            scriptContent = '#!/bin/bash\n' + scriptContent;
                        }
                        const scriptFile = new File(server, scriptFilePath);
                        await unwrap(scriptFile.write(scriptContent, { superuser: 'try' }));
                        await runCommand(['chmod', '+x', scriptFilePath], { superuser: 'try' });
                        processedScripts.push({ filePath: scriptFilePath });
                    } else if (content) {
                        processedScripts.push({ command: `/bin/bash -c "${content.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"` });
                    }
                }

                envObject['customTaskConfig_scripts'] = JSON.stringify(processedScripts);
                envObject['customTaskConfig_executionMode'] = execModeValue;
                envObject['customTaskConfig_filePath'] = '';
                envObject['customTaskConfig_filePath_flag'] = 'false';
                envObject['customTaskConfig_command'] = '';
                envObject['customTaskConfig_command_flag'] = 'false';
                scriptPath = '/opt/45drives/houston/scheduler/scripts/run-custom-task.py';
            } else if (commandValue && commandValue.includes('\n')) {
                // Legacy single multi-line script
                const scriptDir = '/opt/45drives/houston/scheduler/user_scripts';
                const scriptFilePath = `${scriptDir}/${taskInstance.name}.sh`;

                await runCommand(['mkdir', '-p', scriptDir], { superuser: 'try' });

                let scriptContent = commandValue;
                if (!scriptContent.startsWith('#!')) {
                    scriptContent = '#!/bin/bash\n' + scriptContent;
                }

                const scriptFile = new File(server, scriptFilePath);
                await unwrap(scriptFile.write(scriptContent, { superuser: 'try' }));
                await runCommand(['chmod', '+x', scriptFilePath], { superuser: 'try' });

                envObject['customTaskConfig_filePath'] = scriptFilePath;
                envObject['customTaskConfig_filePath_flag'] = 'true';
                envObject['customTaskConfig_command'] = '';
                envObject['customTaskConfig_command_flag'] = 'false';
                scriptPath = scriptFilePath;
            } else {
                scriptPath = pathParam?.value || '/opt/45drives/houston/scheduler/scripts/undefined.py';
            }
        } else {
            const scriptFileName = this.getScriptFromTemplateName(templateName);
            scriptPath = `/opt/45drives/houston/scheduler/scripts/${scriptFileName}.py`;
        }

        // Validate the final env (after Custom Task script extraction) for both backends.
        this.serializeEnvObject(envObject);

        // === DAEMON path ===
        if (this.isDaemon()) {
            const scope = await this.desiredScopeFor(taskInstance);
            const oldName = opts?.oldName ?? taskInstance.name;

            await daemon.updateTask(
                templateName,
                oldName,
                envObject,
                scriptPath,
                taskInstance.schedule,
                taskInstance.notes ?? '',
                scope
            );

            return;
        }

        // === LEGACY path  ===
        if (templateName === 'CloudSyncTask') {
            envObject['RCLONE_CONFIG'] = '/root/.config/rclone/rclone.conf';
            envObject['cloudSyncConfig_rclone_config_path'] = '/root/.config/rclone/rclone.conf';
        }

        const envKeyValuesString = this.serializeEnvObject(envObject);

        const houstonSchedulerPrefix = 'houston_scheduler_';
        const oldTemplateName = opts?.oldTemplateName
            ? this.normalizeTemplateKey(opts.oldTemplateName)
            : templateName;
        const oldName = this.assertSafeTaskName(opts?.oldName ?? taskInstance.name);

        // A rename or template change moves every unit/env/json/notes file to a new base
        // name, so the old set has to be torn down and the task recreated from scratch.
        if (oldName !== taskInstance.name || oldTemplateName !== templateName) {
            const oldFullName = `${houstonSchedulerPrefix}${oldTemplateName}_${oldName}`;
            try { await runCommand(['systemctl', 'stop', `${oldFullName}.timer`], { superuser: 'try' }); } catch { }
            try { await runCommand(['systemctl', 'disable', `${oldFullName}.timer`], { superuser: 'try' }); } catch { }
            try { await runCommand(['systemctl', 'stop', `${oldFullName}.service`], { superuser: 'try' }); } catch { }
            try { await removeTask(oldFullName); } catch (e) { console.warn(`failed to remove ${oldFullName}:`, e); }
            await this.registerTaskInstance(taskInstance);
            return;
        }

        const baseName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;
        const envFilePath = `/etc/systemd/system/${baseName}.env`;
        const jsonFilePath = `/etc/systemd/system/${baseName}.json`;

        // NOTE: Schedule JSON is NOT updated here - use updateSchedule() for that.
        // We only update the env file and regenerate the service files from it.
        // This prevents unnecessary and risky file replace operations when editing task parameters.

        // Update env file (include scheduleJsonPath for tasks with intervals or runOnBoot)
        let finalEnvString = envKeyValuesString;
        if (taskInstance.schedule.intervals.length > 0 || taskInstance.schedule.runOnBoot) {
            finalEnvString += `\nscheduleJsonPath=${jsonFilePath}`;
        }
        const envFile = new File(server, envFilePath);
        // write (not replace) — the env file may not exist yet for tasks created elsewhere
        await unwrap(envFile.write(finalEnvString, { superuser: 'try' }));
        console.log('env file updated successfully');

        // Regenerate the systemd units from the env
        await createStandaloneTask(templateName, scriptPath, envFilePath);

        // Reload the systemd daemon
        await runCommand(['systemctl', 'daemon-reload'], { superuser: 'try' });

    }


    async updateTaskNotes(taskInstance) {
        await this.ensureBackend();
        //populate data from env file and then delete + recreate task files
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        // --- DAEMON
        if (this.isDaemon()) {
            const scope = await this.desiredScopeFor(taskInstance);
            // Re-emit the task with updated notes (idempotent in daemon)
            const envKeyValues = taskInstance.parameters.asEnvKeyValues();
            const envObject = this.parseEnvKeyValues(envKeyValues, templateName);
            envObject['taskName'] = taskInstance.name;

            let scriptPath = '';
            if (templateName === 'CustomTask') {
                const pathParam = taskInstance.parameters?.children?.find((c: any) => c.key === 'path');
                scriptPath = pathParam?.value || '/opt/45drives/houston/scheduler/scripts/undefined.py';
            } else {
                const scriptFileName = this.getScriptFromTemplateName(templateName);
                scriptPath = `/opt/45drives/houston/scheduler/scripts/${scriptFileName}.py`;
            }

            await daemon.createTask(
                templateName, 
                envObject, 
                scriptPath, 
                taskInstance.schedule, 
                taskInstance.notes ?? '', 
                scope
            );
            return;
        }

        // === LEGACY path  ===
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const notesFilePath = `/etc/systemd/system/${houstonSchedulerPrefix}${templateName}_${taskInstance.name}.txt`;

        console.log('notesFilePath:', notesFilePath);

        const notesFile = new File(server, notesFilePath);
        await unwrap(notesFile.write(taskInstance.notes ?? '', { superuser: 'try' }));
        console.log('notes file updated successfully');
    }

    async unregisterTaskInstance(taskInstance: TaskInstanceType) {
        await this.ensureBackend();
        //delete task + associated files
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        if (this.isDaemon()) {
            await daemon.deleteTask(templateName, taskInstance.name);
            await new TaskExecutionLog([]).removeDebugLogForTask(taskInstance);
            return;
        }

        // === LEGACY path  ===
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;
        if (taskInstance.schedule.enabled) {
            await this.disableSchedule(taskInstance);
        }
        await removeTask(fullTaskName);
        await new TaskExecutionLog([]).removeDebugLogForTask(taskInstance);

        // Clean up user script file for CustomTask if it exists
        if (templateName === 'CustomTask') {
            const userScriptPath = `/opt/45drives/houston/scheduler/user_scripts/${taskInstance.name}.sh`;
            await runCommand(['rm', '-f', userScriptPath], { superuser: 'try' }).catch(() => {});
        }

        console.log(`${fullTaskName} removed`);
    }
    
    async runTaskNow(taskInstance: TaskInstanceType): Promise<string> {
        await this.ensureBackend();
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        // Helper: poll until the service is no longer running
        const waitForFinalStatus = async (): Promise<string> => {
            let finalStatus = 'Unknown';

            while (true) {
                const status = await this.getServiceStatus(taskInstance);
                if (status) {
                    finalStatus = status;
                }

                if (
                    status === 'Completed' ||
                    status === 'Inactive (Disabled)' || // covers manual stop
                    status === 'Failed'
                ) {
                    break;
                }

                await new Promise(r => setTimeout(r, 1000));
            }

            return finalStatus;
        };

        if (this.isDaemon()) {
            await daemon.runNow(templateName, taskInstance.name);
            const finalStatus = await waitForFinalStatus();
            console.log(
                `Task ${templateName}_${taskInstance.name} finished with status: ${finalStatus}`
            );
            return finalStatus;
        }

        // === LEGACY path  ===
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;
        const serviceUnit = `${fullTaskName}.service`;

        console.log(`Running ${fullTaskName}...`);
        await this.resetFailedQuiet(serviceUnit);
        await runTask(fullTaskName);

        const finalStatus = await waitForFinalStatus();
        console.log(`Task ${fullTaskName} completed with status: ${finalStatus}`);
        return finalStatus;
    }

    async stopTaskNow(taskInstance: TaskInstanceType) {
        await this.ensureBackend();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        // === DAEMON path ===
        if (this.isDaemon()) {
            await daemon.stopTask(templateName, taskInstance.name);
            return;
        }

        // === LEGACY path ===
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        console.log(`Stopping ${fullTaskName}...`);
        await stopTask(fullTaskName);
        console.log(`Task ${fullTaskName} stopped.`);
    }

    /**
     * Set a one-shot env flag on the task and then start it.
     * The flag auto-clears after the run completes.
     */
    private async runWithFlag(taskInstance: TaskInstanceType, flagKey: string): Promise<string> {
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        await setEnvFlag(fullTaskName, flagKey, 'true');
        return this.runTaskNow(taskInstance);
    }

    async dryRunTask(taskInstance: TaskInstanceType): Promise<string> {
        return this.runWithFlag(taskInstance, 'zfsRepConfig_sendOptions_dryRun');
    }

    async resumeTask(taskInstance: TaskInstanceType): Promise<string> {
        return this.runWithFlag(taskInstance, 'zfsRepConfig_sendOptions_resumeOnly');
    }

    async getTimerStatus(ti: TaskInstanceType): Promise<string | false> {
        await this.ensureBackend();
        const log = new TaskExecutionLog([]);
        const tplKey = this.templateKey(ti, this.normalizeTemplateKey(ti.template.name));

        if (this.isDaemon()) {
            try {
                const st: any = await this.fetchStatus(ti);
                const unit = String(st?.unit || await this.unitNameFor(ti));
                const output = String(st?.timer || '');
                return this.parseTaskStatus(output, unit, log, ti);
            } catch (e) {
                console.warn('GetStatus(timer) failed:', e);
                return false;
            }
        }

        // Legacy / direct systemctl path
        const unit = await this.unitNameFor(ti);
        try {
            const { stdout, stderr, exitStatus } = await runCommand(
                [
                    'systemctl', 'show', `${unit}.timer`, '--no-pager',
                    '--property',
                    'LoadState,ActiveState,SubState,Result,LastTriggerUSec,LastTrigger,NextElapseUSecRealtime,MergedUnit',
                ],
                { superuser: 'try' }
            );

            if (exitStatus !== 0) {
                if (/not found/i.test(stdout) || /not found/i.test(stderr)) {
                    return this.parseTaskStatus('', unit, log, ti);
                }
                console.warn(`getTimerStatus(${unit}):`, stderr || stdout);
                return false;
            }

            return this.parseTaskStatus(stdout || '', unit, log, ti);
        } catch (e: any) {
            console.warn(`getTimerStatus(${unit}) error:`, errorString(e));
            return false;
        }

    }
    

    async getServiceStatus(ti: TaskInstanceType): Promise<string | false> {
        await this.ensureBackend();
        const log = new TaskExecutionLog([]);
        const tplKey = this.templateKey(ti, this.normalizeTemplateKey(ti.template.name));

        if (this.isDaemon()) {
            try {
                const st: any = await this.fetchStatus(ti);
                const unit = String(st?.unit || await this.unitNameFor(ti));      // <— NEW
                const output = String(st?.service || '');
                return this.parseTaskStatus(output, unit, log, ti);
            } catch {
                const unit = await this.unitNameFor(ti);                          // <— NEW
                return this.parseTaskStatus('', unit, log, ti);
            }
        }

        // Legacy / direct systemctl path
        const unit = await this.unitNameFor(ti);
        try {
            const { stdout, stderr, exitStatus } = await runCommand(
                [
                    'systemctl', 'show', `${unit}.service`, '--no-pager',
                    '--property',
                    'LoadState,ActiveState,SubState,Result,ActiveEnterTimestampUSec,ActiveEnterTimestamp,ExecMainStartTimestampUSec,ExecMainStartTimestamp,StartLimitBurst,NRestarts,MergedUnit',
                ],
                { superuser: 'try' }
            );

            if (exitStatus !== 0) {
                if (/not found/i.test(stdout) || /LoadState=not-found/.test(stdout)) {
                    return this.parseTaskStatus('', unit, log, ti);
                }
                console.warn(`getServiceStatus(${unit}):`, stderr || stdout);
                return false;
            }

            return this.parseTaskStatus(stdout || '', unit, log, ti);
        } catch (e: any) {
            console.warn(`getServiceStatus(${unit}) error:`, errorString(e));
            return false;
        }

    }

    private parseShow(output: string) {
        const m = new Map<string, string>();
        for (const line of (output || '').split(/\r?\n/)) {
            const i = line.indexOf('=');
            if (i > 0) m.set(line.slice(0, i), line.slice(i + 1));
        }

        const intOrUndefined = (k: string): number | undefined => {
            const v = m.get(k);
            if (v == null || v === '') return undefined;
            const n = Number(v);
            return Number.isFinite(n) ? n : undefined;
        };

        const ts = (numKey: string, strKey: string) =>
            parseSystemdTimestampUSec(m.get(numKey)) || parseSystemdTimestampUSec(m.get(strKey));

        const activeState = m.get('ActiveState') || '';
        const running = isUnitRunning(activeState);

        // Prefer the ExecMain pair; fall back to the ActiveEnter pair as a unit.
        let serviceStartUSec =
            ts('ExecMainStartTimestampUSec', 'ExecMainStartTimestamp');
        let serviceExitUSec =
            ts('ExecMainExitTimestampUSec', 'ExecMainExitTimestamp');
        if (!serviceStartUSec && !serviceExitUSec) {
            serviceStartUSec = ts('ActiveEnterTimestampUSec', 'ActiveEnterTimestamp');
            serviceExitUSec = ts('InactiveEnterTimestampUSec', 'InactiveEnterTimestamp');
        } else if (!serviceStartUSec) {
            serviceStartUSec = ts('ActiveEnterTimestampUSec', 'ActiveEnterTimestamp');
        }
        // A live run's stop time always belongs to an older cycle.
        if (running || (serviceStartUSec && serviceExitUSec && serviceExitUSec < serviceStartUSec)) {
            serviceExitUSec = 0;
        }

        return {
            load: m.get('LoadState') || '',
            active: activeState,
            sub: m.get('SubState') || '',
            result: m.get('Result') || '',
            startLimitBurst: intOrUndefined('StartLimitBurst'),
            nRestarts: intOrUndefined('NRestarts'),
            // timers
            lastTriggerUSec: ts('LastTriggerUSec', 'LastTrigger'),
            nextElapseUSec: parseSystemdTimestampUSec(m.get('NextElapseUSecRealtime')),
            serviceStartUSec,
            serviceExitUSec,
        };
    }

    private async parseTaskStatus(
        output: string,
        unit: string,
        log: TaskExecutionLog,
        ti: TaskInstanceType
    ): Promise<string | false> {
        try {
            // Fast path: systemctl show
            if (output.includes('ActiveState=')) {
                const s = this.parseShow(output);

                if (s.active === 'active' && s.sub === 'waiting') return 'Active (Pending)';
                if (s.active === 'active' && s.sub === 'running') return 'Active (Running)';
                if (s.active === 'activating' && s.sub === 'auto-restart') {
                    // StartLimitBurst=1 means no retry attempt beyond the first run.
                    if (typeof s.startLimitBurst === 'number' && s.startLimitBurst <= 1) {
                        return 'Failed';
                    }
                    return 'Failed (Restarting)';
                }

                if (s.active === 'inactive' && s.sub === 'dead') {
                    // Result=success is systemd's default for never-run units
                    // AND the state after `systemctl reset-failed`.  Only trust
                    // it as "actually completed" when ExecMainStartTimestamp
                    // proves the service ran.  When timestamps are cleared
                    // (Type=notify exit, reset-failed), fall through to
                    // 'Inactive (Disabled)' and let getDisplayMeta's .lastrun
                    // override handle genuinely-completed tasks.
                    const hasRun = !!s.serviceStartUSec;

                    if (s.result === 'success' && hasRun) {
                        return 'Completed';
                    }

                    if (!hasRun) {
                        return 'Inactive (Disabled)';
                    }

                    let recentlyCompleted = false;
                    try {
                        recentlyCompleted = await log.wasTaskRecentlyCompleted(ti);
                    } catch (_) {
                        // swallow
                    }
                    return recentlyCompleted ? 'Completed' : 'Inactive (Disabled)';
                }

                if (s.active === 'failed' || s.sub === 'failed') return 'Failed';
                // Covers stop-sigterm, final-sigterm and final-sigkill while processes shut down.
                if (s.active === 'deactivating') return 'Stopping...';
                const base = s.active || 'unknown';
                return s.sub ? `${base} (${s.sub})` : base;
            }

            // Fallback: systemctl status text
            const m = output.match(/^\s*Active:\s*([a-z]+)\s*\(([^)]*)\)/im);
            if (!m) return 'Unit inactive or not found.';

            const stateText = `${m[1]} (${m[2]})`;
            if (m[1] === 'deactivating') return 'Stopping...';
            switch (stateText) {
                case 'activating (start)': return 'Starting...';
                case 'active (waiting)': return 'Active (Pending)';
                case 'active (running)': return 'Active (Running)';
                case 'inactive (dead)': {
                    const unitEsc = unit.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                    const succeededRegex = new RegExp(`${unitEsc}\\.service: Succeeded`, 'm');
                    const noJournal = /No journal files were opened|You are currently not seeing messages/.test(output);
                    if (succeededRegex.test(output)) return 'Completed';

                    let recentlyCompleted = false;
                    try {
                        if (!noJournal) {
                            recentlyCompleted = await log.wasTaskRecentlyCompleted(ti);
                        }
                    } catch (_) {
                        /* swallow */
                    }
                    return recentlyCompleted ? 'Completed' : 'Inactive (Disabled)';
                }
                default:
                    return stateText;
            }
        } catch (e) {
            console.error(`Error parsing status for ${unit}:`, e);
            return false;
        }
    }

    /** Strip the numeric tail off a systemd StatusText so the phase name can be shown next to the percentage. */
    private extractProgressLabel(txt: string): string | null {
        const s = txt
            // New replication statuses may end with an explicit duplicate "— 29.9%".
            .replace(/[\s—-]+\d+(?:\.\d+)?\s*%\s*$/, '')
            // Liveness statuses carry the percentage mid-string: "Transferring… 33.3% complete (still active; …)".
            .replace(/\s*\d+(?:\.\d+)?\s*%\s*complete\b/i, '')
            .replace(/\s*\d+\s*\/\s*\d+\s*\(\s*\d+(?:\.\d+)?\s*%\s*\)\s*$/, '')
            .replace(/\s*\d+(?:\.\d+)?\s*%\s*(?:complete)?\s*$/i, '')
            .replace(/[…\.]+\s*$/, '')
            .replace(/[\s—:-]+$/, '')
            .trim();
        return s || null;
    }

    /** A byte-count status ("1.2 MiB sent") means no percentage exists, unlike a transitional status that merely omits one. */
    private isByteProgress(txt: string): boolean {
        return /\b\d+(?:\.\d+)?\s*(?:[KMGT]iB|B)\s+sent\b/i.test(txt);
    }

    private parseProgressText(txt: string): { percent: number | null; label: string | null; indeterminate: boolean } {
        const match = txt.match(/(\d+(?:\.\d+)?)%/);
        if (match) {
            return { percent: parseFloat(match[1]), label: this.extractProgressLabel(txt), indeterminate: false };
        }
        return { percent: null, label: txt || null, indeterminate: this.isByteProgress(txt) };
    }

    async getTaskProgress(taskInstance: TaskInstanceType): Promise<{ percent: number | null; label: string | null; indeterminate: boolean }> {
        await this.ensureBackend();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        // === DAEMON path ===
        if (this.isDaemon()) {
            try {
                const st: any = await daemon.getStatus(templateName, taskInstance.name);
                return this.parseProgressText(String(st?.service || ''));
            } catch {
                return { percent: null, label: null, indeterminate: false };
            }
        }

        // === LEGACY path ===
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        try {
            const { stdout } = await runCommand(
                ['systemctl', 'show', `${fullTaskName}.service`, '--property=StatusText', '--value'],
                { superuser: 'try' }
            );
            return this.parseProgressText((stdout || '').trim());
        } catch {
            return { percent: null, label: null, indeterminate: false };
        }
    }



    async enableSchedule(taskInstance) {
        await this.ensureBackend();
        if (this.isDaemon()) {
            await daemon.enableSchedule(this.normalizeTemplateKey(taskInstance.template.name), taskInstance.name, true);
            taskInstance.schedule.enabled = true;
            return;
        }

        const houstonSchedulerPrefix = 'houston_scheduler_';
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        try {
            const timerName = `${fullTaskName}.timer`;

            // systemctl enable
            await runCommand(['systemctl', 'enable', timerName], { superuser: 'try' });

            console.log(`${timerName} has been enabled and started`);
            taskInstance.schedule.enabled = true;

            await this.updateSchedule(taskInstance);
        } catch (error) {
            console.error(errorString(error));
            return false;
        }
    }

    async disableSchedule(taskInstance) {
        await this.ensureBackend();
        if (this.isDaemon()) {
            await daemon.enableSchedule(this.normalizeTemplateKey(taskInstance.template.name), taskInstance.name, false);
            taskInstance.schedule.enabled = false;
            return;
        }

        const houstonSchedulerPrefix = 'houston_scheduler_';
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        try {
            const timerName = `${fullTaskName}.timer`;
            const serviceName = `${fullTaskName}.service`;

            // Stop and disable the timer to prevent future scheduled runs.
            await runCommand(['systemctl', 'stop', timerName], { superuser: 'try' });
            await runCommand(['systemctl', 'disable', timerName], { superuser: 'try' });

            // Also stop the service and reset its failure state so any
            // in-progress retry cycle is halted immediately.
            // These are non-fatal — service may not be loaded if it never ran.
            try { await runCommand(['systemctl', 'stop', serviceName], { superuser: 'try' }); } catch {}
            await this.resetFailedQuiet(serviceName);

            console.log(`${timerName} and ${serviceName} have been stopped and disabled`);
            taskInstance.schedule.enabled = false;

            await this.updateSchedule(taskInstance);
        } catch (error) {
            console.error(errorString(error));
            return false;
        }

    }

    async updateSchedule(taskInstance) {
        await this.ensureBackend();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        if (this.isDaemon()) {
            const scope = await this.desiredScopeFor(taskInstance);
            const envKeyValues = taskInstance.parameters.asEnvKeyValues();
            const envObject = this.parseEnvKeyValues(envKeyValues, templateName);
            envObject['taskName'] = taskInstance.name;

            const scriptFileName = this.getScriptFromTemplateName(templateName);
            const scriptPath = `/opt/45drives/houston/scheduler/scripts/${scriptFileName}.py`;

            const scheduleForDbus = this.toPlain(taskInstance.schedule);
            await daemon.createTask(
                templateName, 
                envObject, 
                scriptPath, 
                scheduleForDbus, 
                taskInstance.notes ?? '', 
                scope
            );
            await daemon.enableSchedule(templateName, taskInstance.name, !!taskInstance.schedule.enabled);
            return;
        }

        const templateTimerPath = `/opt/45drives/houston/scheduler/templates/Schedule.timer`;

        const houstonSchedulerPrefix = 'houston_scheduler_';
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;
        const jsonFilePath = `/etc/systemd/system/${fullTaskName}.json`;

        const jsonFile = new File(server, jsonFilePath);
        const jsonString = JSON.stringify(taskInstance.schedule, null, 2);
        // write (not replace) — a task saved without a schedule has no JSON file yet
        await unwrap(jsonFile.write(jsonString, { superuser: 'try' }));

        // Validate the write succeeded
        const written = await unwrap(jsonFile.read());
        try {
            JSON.parse(String(written));
            console.log('json file created and content written successfully');
        } catch (e) {
            console.error('JSON validation failed after write:', e);
            throw new Error('Failed to write valid schedule JSON - backup available at ' + jsonFilePath + '~');
        }

        if (taskInstance.schedule.enabled) {
            await createScheduleForTask(fullTaskName, templateTimerPath, jsonFilePath);

            // Reload and restart timer (without OnBootSec so it doesn't fire now).
            await runCommand(['systemctl', 'daemon-reload'], { superuser: 'try' });
            await runCommand(['systemctl', 'restart', `${fullTaskName}.timer`], { superuser: 'try' });

            // Phase 2: inject OnBootSec=0s AFTER the timer is running.
            // Do NOT daemon-reload here — that would cause systemd to
            // immediately fire the timer (since boot time has already
            // passed). The on-disk change is picked up on next actual
            // system boot, which is the correct "run on boot" behavior.
            if (taskInstance.schedule.runOnBoot) {
                const timerPath = `/etc/systemd/system/${fullTaskName}.timer`;
                const timerFile = new File(server, timerPath);
                const currentContent = String(await unwrap(timerFile.read()));
                if (!currentContent.includes('OnBootSec=')) {
                    const updatedContent = currentContent.replace('Persistent=false', 'OnBootSec=0s\nPersistent=false');
                    await unwrap(timerFile.replace(updatedContent, { superuser: 'try' }));
                }
            }
        }
    }

    async deleteSchedule(taskInstance: TaskInstanceType) {
        await this.ensureBackend();
        const templateName = this.normalizeTemplateKey(taskInstance.template.name);

        // === DAEMON path ===
        if (this.isDaemon()) {
            await daemon.clearSchedule(templateName, taskInstance.name);
            taskInstance.schedule.enabled = false;
            taskInstance.schedule.intervals = [];
            return true;
        }
        const houstonSchedulerPrefix = 'houston_scheduler_';
        const fullTaskName = `${houstonSchedulerPrefix}${templateName}_${taskInstance.name}`;

        const timerUnit = `${fullTaskName}.timer`;
        const jsonPath = `/etc/systemd/system/${fullTaskName}.json`;
        const timerPath = `/etc/systemd/system/${timerUnit}`;

        try {
            const stateful: Array<Promise<any>> = [];

            // Stop / disable timer (ignore errors)
            await runCommand(['systemctl', 'stop', timerUnit], { superuser: 'try' }).catch(() => { });
            await runCommand(['systemctl', 'disable', timerUnit], { superuser: 'try' }).catch(() => { });

            // Remove timer + schedule json
            await runCommand(['rm', '-f', timerPath], { superuser: 'try' });
            await runCommand(['rm', '-f', jsonPath], { superuser: 'try' });

            // Clean up state and reload systemd
            await this.resetFailedQuiet();
            await runCommand(['systemctl', 'daemon-reload'], { superuser: 'try' });

            taskInstance.schedule.enabled = false;
            taskInstance.schedule.intervals = [];

            console.log(`Schedule removed for ${fullTaskName}`);
            return true;
        } catch (e) {
            console.error(errorString(e));
            return false;
        }
    }

    /**
     * Migrate old task-level env retention values into per-interval retention.
     * Only applies when intervals exist but none of them carry their own retention.
     * Returns true if migration was performed (caller should re-save the task).
     */
    private migrateEnvRetentionToIntervals(
        templateKey: string,
        params: Record<string, any>,
        schedule: TaskSchedule
    ): boolean {
        if (!schedule.intervals.length) return false;

        // Check if any interval already has retention (new-style task)
        const anyHasRetention = schedule.intervals.some((iv: any) => iv.retention);

        // Detect whether old-style retention keys exist in the params
        let hasOldKeys = false;
        if (templateKey === 'ZfsReplicationTask') {
            hasOldKeys = (
                'zfsRepConfig_snapshotRetention_source_retentionTime' in params ||
                'zfsRepConfig_snapshotRetention_source_retentionUnit' in params ||
                'zfsRepConfig_snapshotRetention_destination_retentionTime' in params ||
                'zfsRepConfig_snapshotRetention_destination_retentionUnit' in params
            );
        } else if (templateKey === 'AutomatedSnapshotTask') {
            hasOldKeys = (
                'autoSnapConfig_snapshotRetention_retentionTime' in params ||
                'autoSnapConfig_snapshotRetention_retentionUnit' in params
            );
        }

        if (!hasOldKeys) return false;

        let srcTime = 0, srcUnit = '', dstTime = 0, dstUnit = '';

        if (templateKey === 'ZfsReplicationTask') {
            srcTime = parseInt(params['zfsRepConfig_snapshotRetention_source_retentionTime'] || '0', 10);
            srcUnit = params['zfsRepConfig_snapshotRetention_source_retentionUnit'] || '';
            dstTime = parseInt(params['zfsRepConfig_snapshotRetention_destination_retentionTime'] || '0', 10);
            dstUnit = params['zfsRepConfig_snapshotRetention_destination_retentionUnit'] || '';
        } else if (templateKey === 'AutomatedSnapshotTask') {
            srcTime = parseInt(params['autoSnapConfig_snapshotRetention_retentionTime'] || '0', 10);
            srcUnit = params['autoSnapConfig_snapshotRetention_retentionUnit'] || '';
        }

        // Migrate values into intervals only if they don't already have retention
        if (!anyHasRetention && (srcTime > 0 || dstTime > 0)) {
            console.log(`[migration] Migrating env retention to per-interval for ${templateKey}`);

            for (const interval of schedule.intervals) {
                const retention: any = {};
                if (srcTime > 0) {
                    retention.source = { retentionTime: srcTime, retentionUnit: srcUnit };
                }
                if (dstTime > 0) {
                    retention.destination = { retentionTime: dstTime, retentionUnit: dstUnit };
                }
                (interval as any).retention = retention;
            }
        }

        // Always return true if old keys existed — they need to be stripped on re-save
        console.log(`[migration] Old retention env keys detected for ${templateKey} — will re-save to remove them`);
        return true;
    }

    parseIntervalIntoString(interval) {
        const elements: string[] = [];

        function getMonthName(number) {
            const months = ['January', 'February', 'March', 'April', 'May', 'June',
                'July', 'August', 'September', 'October', 'November', 'December'];
            return months[number - 1] || 'undefined';
        }

        function getDaySuffix(day) {
            if (day > 3 && day < 21) return 'th';
            switch (day % 10) {
                case 1: return 'st';
                case 2: return 'nd';
                case 3: return 'rd';
                default: return 'th';
            }
        }

        function formatUnit(value, type) {
            if (value === '*') {
                return type === 'minute' ? 'every minute' :
                    type === 'hour' ? 'every hour' : `every ${type}`;
            } else if (value.startsWith('*/')) {
                const interval = value.slice(2);
                return `every ${interval} ${type}${interval > 1 ? 's' : ''}`;
            } else if (value.includes('/')) {
                const [base, step] = value.split('/');
                if (type === 'day') {
                    return `every ${step} days starting on the ${base}${getDaySuffix(parseInt(base))}`;
                }
                return `every ${step} ${type}${step > 1 ? 's' : ''} starting from ${base}`;
            } else if (value === '0' && type === 'minute') {
                return 'at the start of the hour';
            } else if (value === '0' && type === 'hour') {
                return 'at midnight';
            } else if (type === 'day') {
                return `on the ${value}${getDaySuffix(parseInt(value))} of the month`;
            } else if (type === 'month') {
                return `in ${getMonthName(parseInt(value))}`;
            }
            return `at ${value} ${type}`;
        }

        const formattedMinute = interval.minute ? formatUnit(interval.minute.value.toString(), 'minute') : null;
        const formattedHour = interval.hour ? formatUnit(interval.hour.value.toString(), 'hour') : null;

        // Special case for "at midnight"
        if (formattedMinute === null && formattedHour === 'at midnight') {
            elements.push('at midnight');
        } else {
            if (formattedMinute) elements.push(formattedMinute);
            if (formattedHour) elements.push(formattedHour);
        }

        const day = interval.day ? formatUnit(interval.day.value.toString(), 'day') : "every day";
        const month = interval.month ? formatUnit(interval.month.value.toString(), 'month') : "every month";
        const year = interval.year ? formatUnit(interval.year.value.toString(), 'year') : "every year";

        // Push only non-null values
        if (day) elements.push(day);
        if (month) elements.push(month);
        if (year) elements.push(year)

        if (interval.dayOfWeek && interval.dayOfWeek.length > 0) {
            elements.push(`on ${interval.dayOfWeek.join(', ')}`);
        }

        return elements.filter(e => e).join(', ');
    }

    // One function to produce: "Weekly — Fri @ 13:00", "Daily — @ 11:22 (starts Aug 18, 2025)",
    // "Hourly — every 15 min", "Monthly — on 18 @ 11:22", etc.
    describeInterval(interval: any): string {
        const v = (k: 'minute' | 'hour' | 'day' | 'month' | 'year') =>
            interval?.[k]?.value?.toString?.() ?? '*';

        const pad2 = (n: string | number) => String(n).padStart(2, '0');
        const minute = v('minute'), hour = v('hour'), day = v('day'),
            month = v('month'), year = v('year');

        // --- Day-of-week normalization (accepts "Fri", "Friday", 5, "5")
        const rawDows: any[] = Array.isArray(interval?.dayOfWeek) ? interval.dayOfWeek : [];
        const toDowIndex = (x: any): number => {
            if (typeof x === 'number') return x;
            const s = String(x).trim();
            if (/^\d+$/.test(s)) { const n = Number(s); return (n >= 0 && n <= 6) ? n : NaN; }
            const short = s.slice(0, 3).toLowerCase();
            const map: Record<string, number> = { sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6 };
            return map[short] ?? NaN;
        };
        const dows: number[] = rawDows.map(toDowIndex).filter((n) => Number.isFinite(n)) as number[];

        const dowName = (n: number) => ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][n] ?? String(n);
        const monthName = (m: number) => ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][m - 1];

        const isStar = (s: string) => s === '*';
        const isStep = (s: string) => typeof s === 'string' && s.includes('/');
        const stepN = (s: string) => (s.split('/')[1] ?? '').trim();
        const isFixed = (s: string) => !isStar(s) && !isStep(s);

        const hhmm = () =>
            (hour !== '*' && minute !== '*') ? `${pad2(hour)}:${pad2(minute)}`
                : (hour !== '*' && minute === '*') ? `${pad2(hour)}:00`
                    : '';

        // --- WEEKLY (any DOW wins)
        if (dows.length) {
            const when = hhmm();
            return `Weekly — ${dows.map((d) => dowName(d)).join(', ')}${when ? ` @ ${when}` : ''}`;
        }

        // --- HOURLY (every N minutes / every N hours / :MM each hour)
        if (isStar(hour) && /^\*\/\d+$/.test(minute) && isStar(day) && isStar(month)) {
            return `Hourly — every ${minute.slice(2)} min`;
        }
        if (isStep(hour) && isStar(day) && isStar(month)) {
            const n = stepN(hour);
            return `Hourly — every ${n} hours${(minute !== '*' && !isStep(minute)) ? ` @ :${pad2(minute)}` : ''}`;
        }
        if (isStar(hour) && minute !== '*' && !isStep(minute) && isStar(day) && isStar(month)) {
            return `Hourly — at :${pad2(minute)}`;
        }

        // --- DAILY with explicit start date (never "One-time")
        if (isFixed(year) && isFixed(month) && isFixed(day)) {
            const when = hhmm();
            const start = `${monthName(Number(month))} ${day}, ${year}`;
            return `Daily — ${when ? `@ ${when} ` : ''}(starts ${start})`;
        }

        // --- MONTHLY (day-of-month drives)
        if (!isStar(day) && !isStep(day) && isStar(year)) {
            const when = hhmm();
            if (isStep(month)) {
                return `Monthly — on ${day} every ${stepN(month)} months${when ? ` @ ${when}` : ''}`;
            }
            if (!isStar(month)) {
                return `Monthly — on ${day} in ${monthName(Number(month))}${when ? ` @ ${when}` : ''}`;
            }
            return `Monthly — on ${day}${when ? ` @ ${when}` : ''}`;
        }

        // --- DAILY (default recurring daily)
        const when = hhmm();
        if (isStep(day) && isStar(month)) {
            return `Daily — every ${stepN(day)} days${when ? ` @ ${when}` : ''}`;
        }
        if (isStar(day) && isStar(month)) {
            return `Daily — ${when ? `@ ${when}` : 'any time'}`;
        }

        // --- If month is constrained but not DOW: treat as monthly cadence
        if (!isStar(month)) {
            if (isStep(month)) return `Monthly — every ${stepN(month)} months${when ? ` @ ${when}` : ''}`;
            return `Monthly — in ${monthName(Number(month))}${when ? ` @ ${when}` : ''}`;
        }

        // Fallback: pick a sensible bucket (daily)
        return `Daily — ${when ? `@ ${when}` : 'any time'}`;
    }


}
