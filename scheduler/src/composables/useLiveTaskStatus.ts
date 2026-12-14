import { ref, onUnmounted, watch } from 'vue';
import { isPageHidden, onPageVisibilityChange } from '../utils/pageVisibility';

type AnyTask = any;

const STATUS_REFRESH_CONCURRENCY = 4;
// When task count exceeds this, use batched systemctl queries instead of per-task calls
const BULK_THRESHOLD = 10;
// Idle backoff: with no task running, status is near-static, so poll this much
// slower. Costs up to one interval of delay before "Running" first appears.
const IDLE_BACKOFF_FACTOR = 4;
const IDLE_STATUS_INTERVAL_CAP_MS = 20_000;

function taskId(t: AnyTask) {
    return t?.id ?? t?.uuid ?? t?.name;
}

async function mapWithConcurrency<T>(
    items: T[],
    concurrency: number,
    fn: (item: T) => Promise<void>
) {
    const workerCount = Math.max(1, Math.min(concurrency, items.length));
    let nextIndex = 0;

    await Promise.all(Array.from({ length: workerCount }, async () => {
        while (nextIndex < items.length) {
            const item = items[nextIndex++];
            await fn(item);
        }
    }));
}

export function useLiveTaskStatus(
    tasksRef: { value: AnyTask[] | undefined | null },
    scheduler: any,
    log: any,
    opts?: {
        intervalMs?: number | (() => number);
        progressIntervalMs?: number | (() => number);
        formatMs?: (ms: number) => string;
        completedWindowMs?: number; // how long to show "Completed" before reverting
        onFailure?: (task: AnyTask, statusText: string) => void;
    }
) {
    const statusMap = ref<Record<string, string>>({});
    const lastRunMap = ref<Record<string, string>>({});
    const lastCompletedAtMap = ref<Record<string, number>>({});
    // Epoch ms of each task's next scheduled trigger, used to leave idle backoff early.
    const nextRunMap = ref<Record<string, number>>({});
    const progressMap = ref<Record<string, number | null>>({});
    const progressLabelMap = ref<Record<string, string | null>>({});
    const polling = ref(false);
    let intervalId: number | undefined;
    let progressIntervalId: number | undefined;
    let pollGeneration = 0;
    // Track tasks already reported as failed to avoid duplicate notifications.
    // Maps task id → the "Failed at <timestamp>" label so we re-fire when a
    // NEW failure occurs (different timestamp) even if we never saw "running".
    const notifiedFailures = new Map<string, string>();
    // Suppress notifications on the very first poll (page load) so existing
    // failures don't pop a toast — only new transitions do.
    let initialPollDone = false;

    async function refreshOne(t: AnyTask) {
        const id = taskId(t);
        const completedWindowMs = opts?.completedWindowMs ?? 15_000; // 15s default

        const parseTs = (raw: string | number | undefined | null): number => {
            if (!raw) return 0;
            if (typeof raw === 'number') {
                return raw.toString().length === 10 ? raw * 1000 : raw;
            }

            const s = String(raw).trim();
            if (!s) return 0;

            // Try native parse first
            const native = Date.parse(s);
            if (Number.isFinite(native)) return native;

            // Fallback for "Wed 2026-02-04 16:35:01 AST"
            const m = s.match(/^(?:\w{3})\s+(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\s+([A-Z]{2,4})$/);
            if (!m) return 0;

            const year = Number(m[1]);
            const month = Number(m[2]);
            const day = Number(m[3]);
            const hour = Number(m[4]);
            const minute = Number(m[5]);
            const second = Number(m[6]);
            const tz = m[7];

            const tzOffsets: Record<string, number> = {
                UTC: 0,
                GMT: 0,
                EST: -5,
                EDT: -4,
                CST: -6,
                CDT: -5,
                MST: -7,
                MDT: -6,
                PST: -8,
                PDT: -7,
                AST: -4,
                ADT: -3,
                NST: -3.5,
                NDT: -2.5,
            };

            const offsetHours = tzOffsets[tz];
            if (typeof offsetHours !== 'number') return 0;

            const offsetMinutes = Math.round(offsetHours * 60);
            const utcMs = Date.UTC(year, month - 1, day, hour, minute, second) - offsetMinutes * 60 * 1000;
            return Number.isFinite(utcMs) ? utcMs : 0;
        };

        const fmtMs = (ms: number) => {
            if (!ms) return "Task hasn't run yet.";
            if (opts?.formatMs) return opts.formatMs(ms);
            if (typeof scheduler?.formatLocal === 'function') return scheduler.formatLocal(ms);
            return new Date(ms).toLocaleString();
        };

        const buildLastRunLabel = (statusText: string, ms: number): string => {
            if (!ms) return "";
            const lower = statusText.toLowerCase();
            const ts = fmtMs(ms);

            if (lower.includes('failed')) return `Failed at ${ts}`;
            if (lower.includes('completed')) return `Completed at ${ts}`;
            if (lower.includes('inactive') || lower.includes('disabled')) return `${ts}`;
            return `${ts}`;
        };

        try {
            // ---- Primary path: one call that gives us status + timestamps
            const meta = await scheduler.getDisplayMeta(t);
            nextRunMap.value[id] = Number(meta?.nextRunMs) || 0;

            // derive a better default status based on schedule.enabled
            let schedulerStatusText: string = meta?.statusText ?? '';
            const isFallbackStatus = !schedulerStatusText || schedulerStatusText === '—' || schedulerStatusText === '-';
            if (isFallbackStatus) {
                const enabled = !!t?.schedule?.enabled;
                schedulerStatusText = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
            }

            const lowerScheduler = schedulerStatusText.toLowerCase();

            // If currently running → show live and bail early
            // But don't treat "Failed (Restarting)" as running
            if (
                !lowerScheduler.includes('failed') &&
                (
                    lowerScheduler.includes('active (running)') ||
                    lowerScheduler.includes('starting') ||
                    lowerScheduler.includes('running')
                )
            ) {
                statusMap.value[id] = schedulerStatusText;
                lastRunMap.value[id] = 'Running now...';
                return;
            }

            let label = '';
            let lastCompletedMs = 0;

            const lastRunMs = meta?.lastRunMs || 0;
            if (lastRunMs) {
                label = buildLastRunLabel(schedulerStatusText, lastRunMs);
            }

            // Prefer log so we can inspect exitCode
            let logDerivedStatus: string | undefined;
            const latestStatusFor = log?.getLatestStatusFor ?? log?.getLatestEntryFor;
            if (latestStatusFor) {
                try {
                    const latest = await latestStatusFor.call(log, t);
                    const raw = latest?.finishDate || latest?.startDate;
                    if (latest?.running) {
                        statusMap.value[id] = 'Active (Running)';
                        lastRunMap.value[id] = 'Running now...';
                        return;
                    }
                    if (raw) {
                        const ms = parseTs(raw);

                        if (typeof latest?.exitCode === 'number') {
                            const tsMs = ms || lastRunMs || 0;
                            if (tsMs) {
                                const tsLabel = fmtMs(tsMs);
                                if (latest.exitCode === 0) {
                                    lastCompletedMs = tsMs;
                                    lastCompletedAtMap.value[id] = tsMs;
                                    label = `Completed at ${tsLabel}`;
                                    logDerivedStatus = 'Completed';
                                } else {
                                    label = `Failed at ${tsLabel}`;
                                    logDerivedStatus = 'Failed';
                                }
                            } else {
                                // Exit code known but timestamp missing: still show a meaningful label
                                if (latest.exitCode === 0) {
                                    const now = Date.now();
                                    lastCompletedMs = now;
                                    lastCompletedAtMap.value[id] = now;
                                    label = 'Completed';
                                    logDerivedStatus = 'Completed';
                                } else {
                                    label = 'Failed';
                                    logDerivedStatus = 'Failed';
                                }
                            }
                        } else if (ms) {
                            label = buildLastRunLabel(schedulerStatusText, ms) || `${fmtMs(ms)}`;
                        }
                    }
                } catch {
                    // ignore log errors
                }
            }

            if (!label && lastRunMap.value[id] === 'Running now...') {
                // Avoid "Stopped at" if we can't prove a stop/fail; prefer neutral
                // label = 'Completed';
                label = `Stopped at ${fmtMs(Date.now())}`;
            }

            // Windowed "Completed" override
            let finalStatusText = schedulerStatusText;
            const now = Date.now();
            const latestCompleted = lastCompletedMs || lastCompletedAtMap.value[id] || 0;

            if (
                latestCompleted &&
                now - latestCompleted < completedWindowMs &&
                // !lowerScheduler.includes('failed')
                !lowerScheduler.includes('failed') &&
                !lowerScheduler.includes('inactive')
            ) {
                finalStatusText = 'Completed';
            }

            if ((label === 'Completed' || label === 'Failed') && lastRunMs) {
                const tsLabel = fmtMs(lastRunMs);
                label = label === 'Completed' ? `Completed at ${tsLabel}` : `Failed at ${tsLabel}`;
            }

            // If the original status was a fallback (em-dash) and the log
            // gives us a decisive result, prefer the log-derived status
            if (isFallbackStatus && logDerivedStatus) {
                finalStatusText = logDerivedStatus;
            }

            statusMap.value[id] = finalStatusText;
            lastRunMap.value[id] = label || lastRunMap.value[id] || "Task hasn't run yet.";

            // Notify on newly-detected failures
            if (finalStatusText.toLowerCase().includes('failed')) {
                const failKey = label || finalStatusText;
                const prev = notifiedFailures.get(id);
                if (prev !== failKey) {
                    notifiedFailures.set(id, failKey);
                    // Only fire callback after initial poll (don't toast on page load)
                    if (initialPollDone) {
                        opts?.onFailure?.(t, finalStatusText);
                    }
                }
            } else if (
                finalStatusText.toLowerCase().includes('completed') ||
                finalStatusText.toLowerCase().includes('success')
            ) {
                // Only clear on genuine success so retry cycles don't re-fire the toast
                notifiedFailures.delete(id);
            }

            return;
        } catch (e) {
            console.debug('[useLiveTaskStatus] getDisplayMeta failed; falling back:', e);
        }

        // ---- Fallback (old behavior) ----
        try {
            const enabled = !!t?.schedule?.enabled;
            let status: any;
            try {
                status = enabled ? await scheduler.getTimerStatus(t) : await scheduler.getServiceStatus(t);
            } catch { }
            if (!status) {
                try { status = await scheduler.getServiceStatus(t); } catch { }
            }
            if (!status) {
                try { status = await scheduler.getTimerStatus(t); } catch { }
            }

            // default based on enabled state if we still have nothing
            if (status == null || status === '') {
                statusMap.value[id] = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
            } else {
                statusMap.value[id] = String(status);
            }
        } catch {
            const enabled = !!t?.schedule?.enabled;
            statusMap.value[id] = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
        }

        try {
            // Same idea as above: if we somehow still have nothing, use enabled to choose
            let schedulerStatusText = statusMap.value[id];
            if (!schedulerStatusText) {
                const enabled = !!t?.schedule?.enabled;
                schedulerStatusText = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
            }

            const lower = schedulerStatusText.toLowerCase();

            const latestStatusFor = log?.getLatestStatusFor ?? log?.getLatestEntryFor;
            const latest = await latestStatusFor?.call(log, t);
            const raw = latest?.finishDate ?? latest?.startDate;
            let lastCompletedMs = 0;

            if (raw) {
                const ms = parseTs(raw);

                if (ms) {
                    let label = (() => {
                        if (typeof latest?.exitCode === 'number') {
                            const tsLabel = fmtMs(ms);
                            if (latest.exitCode === 0) {
                                lastCompletedMs = ms;
                                lastCompletedAtMap.value[id] = ms;
                                return `Completed at ${tsLabel}`;
                            }
                            return `Failed at ${tsLabel}`;
                        }

                        if (lower.includes('failed')) return `Failed at ${fmtMs(ms)}`;
                        if (lower.includes('completed')) return `Completed at ${fmtMs(ms)}`;
                        if (lower.includes('inactive') || lower.includes('disabled')) return `${fmtMs(ms)}`;
                        return `${fmtMs(ms)}`;
                    })();

                    let finalStatusText = schedulerStatusText;
                    const now = Date.now();
                    const latestCompleted = lastCompletedMs || lastCompletedAtMap.value[id] || 0;

                    if (
                        latestCompleted &&
                        now - latestCompleted < completedWindowMs &&
                        // !lower.includes('failed')
                        !lower.includes('failed') &&
                        !lower.includes('inactive')
                    ) {
                        finalStatusText = 'Completed';
                    }

                    if ((label === 'Completed' || label === 'Failed') && ms) {
                        const tsLabel = fmtMs(ms);
                        label = label === 'Completed' ? `Completed at ${tsLabel}` : `Failed at ${tsLabel}`;
                    }
                    statusMap.value[id] = finalStatusText;
                    lastRunMap.value[id] = label;

                    // Notify on newly-detected failures (fallback path)
                    if (finalStatusText.toLowerCase().includes('failed')) {
                        const failKey = label || finalStatusText;
                        const prev = notifiedFailures.get(id);
                        if (prev !== failKey) {
                            notifiedFailures.set(id, failKey);
                            if (initialPollDone) {
                                opts?.onFailure?.(t, finalStatusText);
                            }
                        }
                    } else if (
                        finalStatusText.toLowerCase().includes('completed') ||
                        finalStatusText.toLowerCase().includes('success')
                    ) {
                        notifiedFailures.delete(id);
                    }

                    return;
                }
            }

            if (lastRunMap.value[id] === 'Running now...') {
                // lastRunMap.value[id] = 'Completed';
                lastRunMap.value[id] = `Stopped at ${fmtMs(Date.now())}`;
            } else {
                lastRunMap.value[id] = lastRunMap.value[id] ?? "Task hasn't run yet.";
            }
        } catch {
            if (lastRunMap.value[id] === 'Running now...') {
                // lastRunMap.value[id] = 'Completed';
                lastRunMap.value[id] = `Stopped at ${fmtMs(Date.now())}`;
            } else {
                lastRunMap.value[id] = lastRunMap.value[id] ?? "Task hasn't run yet.";
            }
        }
    }

    let refreshAllInFlight: Promise<void> | null = null;
    /**
     * Refresh status for all tasks.
     * @param fromTimer - true when called by setInterval; these calls
     *   coalesce (return the active promise) to avoid stacking polls.
     *   Explicit (non-timer) calls wait for any in-flight poll to finish,
     *   then perform a fresh refresh so the caller always sees post-action
     *   state.
     */
    async function refreshAll(fromTimer = false) {
        if (refreshAllInFlight) {
            if (fromTimer) return refreshAllInFlight;   // timer: coalesce
            await refreshAllInFlight;                   // explicit: wait for current refresh to finish
            if (refreshAllInFlight) return refreshAllInFlight; // another explicit caller already started fresh refresh
        }
        refreshAllInFlight = (async () => {
            try {
                const tasks = tasksRef.value ?? [];
                if (tasks.length > BULK_THRESHOLD && typeof scheduler.getBulkDisplayMeta === 'function') {
                    // Bulk path: 2 systemctl calls total instead of 2*N
                    await refreshAllBulk(tasks);
                } else {
                    await mapWithConcurrency(tasks, STATUS_REFRESH_CONCURRENCY, refreshOne);
                }
                if (!initialPollDone && tasks.length > 0) initialPollDone = true;
            } finally {
                refreshAllInFlight = null;
            }
        })();
        return refreshAllInFlight;
    }

    /**
     * Bulk refresh: single batched systemctl query for all tasks,
     * then distribute results into the status/lastRun maps.
     */
    async function refreshAllBulk(tasks: AnyTask[]) {
        const completedWindowMs = opts?.completedWindowMs ?? 15_000;

        const fmtMs = (ms: number) => {
            if (!ms) return "Task hasn't run yet.";
            if (opts?.formatMs) return opts.formatMs(ms);
            if (typeof scheduler?.formatLocal === 'function') return scheduler.formatLocal(ms);
            return new Date(ms).toLocaleString();
        };

        const buildLastRunLabel = (statusText: string, ms: number): string => {
            if (!ms) return "";
            const lower = statusText.toLowerCase();
            const ts = fmtMs(ms);
            if (lower.includes('failed')) return `Failed at ${ts}`;
            if (lower.includes('completed')) return `Completed at ${ts}`;
            if (lower.includes('inactive') || lower.includes('disabled')) return `${ts}`;
            // "Active (Pending)" with a lastRunMs means the previous run
            // succeeded (failures would show "Failed" status). Show "Completed at".
            if (lower.includes('active') || lower.includes('pending')) return `Completed at ${ts}`;
            return `Completed at ${ts}`;
        };

        let bulkMeta: Map<string, any>;
        try {
            bulkMeta = await scheduler.getBulkDisplayMeta(tasks);
        } catch (e) {
            // If bulk fails entirely, fall back to per-task (reduced concurrency)
            console.warn('[useLiveTaskStatus] Bulk fetch failed, falling back to per-task:', e);
            await mapWithConcurrency(tasks, Math.min(STATUS_REFRESH_CONCURRENCY, 2), refreshOne);
            return;
        }

        for (const t of tasks) {
            const id = taskId(t);
            const meta = bulkMeta.get(id);
            if (!meta) {
                // Task not in bulk results — leave existing status or set fallback
                if (!statusMap.value[id]) {
                    const enabled = !!t?.schedule?.enabled;
                    statusMap.value[id] = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
                }
                continue;
            }
            nextRunMap.value[id] = Number(meta?.nextRunMs) || 0;

            let schedulerStatusText: string = meta.statusText;
            const isFallbackStatus = !schedulerStatusText || schedulerStatusText === '—' || schedulerStatusText === '-';
            if (isFallbackStatus) {
                const enabled = !!t?.schedule?.enabled;
                schedulerStatusText = enabled ? 'Active (pending)' : 'Inactive (Disabled)';
            }

            // For scheduled tasks: if systemd reports "Completed" or "Inactive"
            // but the schedule is enabled, the normal resting state is "Active (Pending)"
            // (the timer is waiting for the next trigger). Only show "Completed"
            // briefly after a recent run (handled by the window check below).
            const enabled = !!t?.schedule?.enabled;
            let lowerScheduler = schedulerStatusText.toLowerCase();
            if (enabled && (lowerScheduler.includes('completed') || lowerScheduler.includes('inactive'))) {
                schedulerStatusText = 'Active (Pending)';
                lowerScheduler = schedulerStatusText.toLowerCase();
            }

            // If currently running
            if (
                !lowerScheduler.includes('failed') &&
                (lowerScheduler.includes('active (running)') || lowerScheduler.includes('starting') || lowerScheduler.includes('running'))
            ) {
                statusMap.value[id] = schedulerStatusText;
                lastRunMap.value[id] = 'Running now...';
                continue;
            }

            let label = '';
            const lastRunMs = meta?.lastRunMs || 0;
            if (lastRunMs) {
                label = buildLastRunLabel(schedulerStatusText, lastRunMs);
            }

            // Windowed "Completed" override
            let finalStatusText = schedulerStatusText;
            const now = Date.now();
            const latestCompleted = lastCompletedAtMap.value[id] || 0;
            if (
                latestCompleted && now - latestCompleted < completedWindowMs &&
                !lowerScheduler.includes('failed') && !lowerScheduler.includes('inactive')
            ) {
                finalStatusText = 'Completed';
            }

            // Track completed timestamps — also seed from lastRunMs when
            // the task is "Active (Pending)" and the last trigger is recent.
            // This catches completions that happen between polls.
            if (lowerScheduler.includes('completed') && lastRunMs) {
                lastCompletedAtMap.value[id] = lastRunMs;
            } else if (
                lastRunMs &&
                !lowerScheduler.includes('failed') &&
                (lowerScheduler.includes('active') || lowerScheduler.includes('pending'))
            ) {
                // If lastRunMs is very recent and we haven't tracked it yet,
                // the task just completed between polls. Seed the completed map.
                const prev = lastCompletedAtMap.value[id] || 0;
                if (lastRunMs > prev && (now - lastRunMs) < completedWindowMs) {
                    lastCompletedAtMap.value[id] = lastRunMs;
                    finalStatusText = 'Completed';
                }
            }

            statusMap.value[id] = finalStatusText;
            lastRunMap.value[id] = label || lastRunMap.value[id] || "Task hasn't run yet.";

            // Notify on newly-detected failures
            if (finalStatusText.toLowerCase().includes('failed')) {
                const failKey = label || finalStatusText;
                const prev = notifiedFailures.get(id);
                if (prev !== failKey) {
                    notifiedFailures.set(id, failKey);
                    if (initialPollDone) {
                        opts?.onFailure?.(t, finalStatusText);
                    }
                }
            } else if (
                finalStatusText.toLowerCase().includes('completed') ||
                finalStatusText.toLowerCase().includes('success')
            ) {
                notifiedFailures.delete(id);
            }
        }
    }

    let refreshProgressInFlight: Promise<void> | null = null;
    async function refreshProgress() {
        if (refreshProgressInFlight) return refreshProgressInFlight;
        refreshProgressInFlight = (async () => {
            try {
                const tasks = tasksRef.value ?? [];
                await mapWithConcurrency(tasks, STATUS_REFRESH_CONCURRENCY, async (t) => {
                    const id = taskId(t);
                    // Only poll progress for running tasks
                    const s = statusMap.value[id];
                    if (!s) return;
                    const lower = s.toLowerCase();
                    const running = !lower.includes('failed') &&
                        (lower.includes('running') || lower.includes('starting'));
                    if (!running) {
                        // Clear stale progress when task is no longer running
                        if (progressMap.value[id] !== undefined) {
                            progressMap.value[id] = null;
                        }
                        progressLabelMap.value[id] = null;
                        return;
                    }
                    try {
                        const result = await scheduler.getTaskProgress(t);
                        // Keep the last known percent when a poll lands on a
                        // status without one ("Starting transfer…", "Finishing
                        // up…"). Dropping to null mid-run flips the bar to the
                        // indeterminate animation and reads as a stuck 100%.
                        // A byte-count status is different: no percentage exists
                        // any more, so the stale one must be cleared.
                        if (result?.indeterminate) {
                            progressMap.value[id] = null;
                        } else if (typeof result?.percent === 'number' && Number.isFinite(result.percent)) {
                            progressMap.value[id] = result.percent;
                        }
                        progressLabelMap.value[id] = result?.label ?? null;
                    } catch {
                        /* keep previous progress; the next poll will correct it */
                    }
                });
            } finally {
                refreshProgressInFlight = null;
            }
        })();
        return refreshProgressInFlight;
    }

    function anyTaskActive(): boolean {
        return Object.values(statusMap.value).some((s) => {
            const lower = (s || '').toLowerCase();
            if (lower.includes('failed')) return false;
            return lower.includes('running') || lower.includes('starting');
        });
    }

    /**
     * True when a timer fires within `withinMs` either side of now. The trailing
     * half keeps the poll fast just after a trigger, which is when the run appears;
     * bounding it also stops a stale past timestamp from pinning us at full rate.
     */
    function triggerImminent(withinMs: number): boolean {
        const now = Date.now();
        return Object.values(nextRunMap.value).some((ms) => ms > 0 && Math.abs(ms - now) <= withinMs);
    }

    function baseIntervals() {
        const rawStatus = typeof opts?.intervalMs === 'function' ? opts.intervalMs() : opts?.intervalMs;
        const status = Number.isFinite(rawStatus as number) ? Math.max(1000, rawStatus as number) : 1500;
        const rawProgress = typeof opts?.progressIntervalMs === 'function'
            ? opts.progressIntervalMs()
            : opts?.progressIntervalMs;
        const progress = Number.isFinite(rawProgress as number) ? Math.max(1000, rawProgress as number) : status;
        return { status, progress };
    }

    // Scale polling interval based on task count to avoid overwhelming cockpit.
    // Use much slower polling at larger scales to keep systemctl/dbus load low.
    function statusIntervalNow(): number {
        const taskCount = (tasksRef.value ?? []).length;
        const base = baseIntervals().status;
        const scaled = taskCount > 250
            ? Math.max(base, 60000)   // 250+ tasks: poll every 60s minimum
            : taskCount > 100
                ? Math.max(base, 45000)   // 101-250 tasks: poll every 45s
                : taskCount > 50
                    ? Math.max(base, 30000)   // 51-100 tasks: poll every 30s
                    : taskCount > 20
                        ? Math.max(base, 15000)   // 21-50 tasks: poll every 15s
                        : base;
        // Nothing is running, so there is no fast-moving state to watch. Back off,
        // but stay at full rate around a due trigger so short runs are still seen.
        // The cap is below some scaled tiers, so never back off to faster than `scaled`.
        const idle = Math.max(scaled, Math.min(IDLE_STATUS_INTERVAL_CAP_MS, scaled * IDLE_BACKOFF_FACTOR));
        if (anyTaskActive() || triggerImminent(idle)) return scaled;
        return idle;
    }

    // Progress text changes more slowly than run-state transitions; poll it less.
    function progressIntervalNow(): number {
        const taskCount = (tasksRef.value ?? []).length;
        const base = baseIntervals().progress;
        const status = statusIntervalNow();
        return taskCount > 100
            ? Math.max(base, status, 60000)
            : taskCount > 50
                ? Math.max(base, status, 45000)
                : taskCount > 20
                    ? Math.max(base, status, 30000)
                    : Math.max(base, status, 10000);
    }

    // Self-rescheduling timeouts rather than setInterval: the delay is recomputed
    // every tick, so task-count growth, a settings change and the idle/active
    // transition all take effect without restarting the poller. The generation
    // guard drops chains left over from a stop()/start() during an in-flight tick.
    function scheduleStatusTick(gen: number) {
        intervalId = window.setTimeout(async () => {
            if (!polling.value || gen !== pollGeneration) return;
            if (!isPageHidden()) {
                try { await refreshAll(true); } catch { /* next tick retries */ }
            }
            if (polling.value && gen === pollGeneration) scheduleStatusTick(gen);
        }, statusIntervalNow());
    }

    function scheduleProgressTick(gen: number) {
        progressIntervalId = window.setTimeout(async () => {
            if (!polling.value || gen !== pollGeneration) return;
            if (!isPageHidden()) {
                try { await refreshProgress(); } catch { /* next tick retries */ }
            }
            if (polling.value && gen === pollGeneration) scheduleProgressTick(gen);
        }, progressIntervalNow());
    }

    function start() {
        if (polling.value) return;
        polling.value = true;
        const gen = ++pollGeneration;
        // Schedule the first tick only once the opening refresh has landed, so its
        // delay is computed from real status rather than the still-empty maps.
        refreshAll().finally(() => {
            if (polling.value && gen === pollGeneration) scheduleStatusTick(gen);
        });
        refreshProgress().finally(() => {
            if (polling.value && gen === pollGeneration) scheduleProgressTick(gen);
        });
    }

    function stop() {
        polling.value = false;
        pollGeneration++;
        if (intervalId) {
            clearTimeout(intervalId);
            intervalId = undefined;
        }
        if (progressIntervalId) {
            clearTimeout(progressIntervalId);
            progressIntervalId = undefined;
        }
    }

    // Ticks are skipped while the page is hidden, so returning to it would otherwise
    // show stale status for up to one interval (20s under idle backoff).
    function restartTicks() {
        if (!polling.value) return;
        if (intervalId) {
            clearTimeout(intervalId);
            intervalId = undefined;
        }
        if (progressIntervalId) {
            clearTimeout(progressIntervalId);
            progressIntervalId = undefined;
        }
        // Bumping the generation makes any tick already mid-flight discard itself.
        const gen = ++pollGeneration;
        refreshAll(true).finally(() => {
            if (polling.value && gen === pollGeneration) scheduleStatusTick(gen);
        });
        refreshProgress().finally(() => {
            if (polling.value && gen === pollGeneration) scheduleProgressTick(gen);
        });
    }

    const unsubscribeVisibility = onPageVisibilityChange((hidden) => {
        if (!hidden) restartTicks();
    });

    async function toggleSchedule(t: AnyTask) {
        const enabled = !!t?.schedule?.enabled;
        if (enabled) {
            await scheduler.disableSchedule(t);
            t.schedule.enabled = false;
        } else {
            await scheduler.enableSchedule(t);
            t.schedule.enabled = true;
        }
        await refreshOne(t);
    }

    function statusFor(t: AnyTask) { return statusMap.value[taskId(t)]; }
    function lastRunFor(t: AnyTask) { return lastRunMap.value[taskId(t)]; }
    function progressFor(t: AnyTask): number | null { return progressMap.value[taskId(t)] ?? null; }
    function progressLabelFor(t: AnyTask): string | null { return progressLabelMap.value[taskId(t)] ?? null; }

    function isCompleted(t: AnyTask): boolean {
        const s = statusFor(t);
        return !!s && s.toLowerCase().includes('completed');
    }

    function isRunningNow(t: AnyTask): boolean {
        const s = statusFor(t);
        if (!s) return false;
        const lower = s.toLowerCase();
        // Don't treat "Failed (Restarting)" as running
        if (lower.includes('failed')) return false;
        return (
            lower.includes('active (running)') ||
            lower.includes('starting') ||
            lower.includes('running')
        );
    }

    function isFailed(t: AnyTask): boolean {
        const s = statusFor(t);
        return !!s && s.toLowerCase().includes('failed');
    }

    function isInactive(t: AnyTask): boolean {
        const s = statusFor(t);
        if (!s) return false;
        const lower = s.toLowerCase();
        return lower.includes('inactive') || lower.includes('disabled');
    }

    function failedCount(): number {
        return Object.values(statusMap.value).filter(
            s => s && s.toLowerCase().includes('failed')
        ).length;
    }

    function failedTaskNames(): string[] {
        const tasks = tasksRef.value ?? [];
        return tasks
            .filter(t => isFailed(t))
            .map(t => t?.name ?? taskId(t));
    }

    onUnmounted(() => { unsubscribeVisibility(); stop(); });
    watch(tasksRef, () => { if (polling.value) refreshAll(true); }, { deep: true });

    return {
        start,
        stop,
        refreshAll,
        toggleSchedule,
        statusFor,
        lastRunFor,
        progressFor,
        progressLabelFor,
        statusMap,
        lastRunMap,
        progressMap,
        progressLabelMap,
        isCompleted,
        isRunningNow,
        isFailed,
        isInactive,
        failedCount,
        failedTaskNames,
    };
}

export function taskStatusClass(status?: string) {
    if (status) {
        const s = status.toLowerCase();

        if (s.includes('failed')) return 'text-danger';
        if (s.includes('inactive') || s.includes('disabled')) return 'text-warning';
        if (s.includes('active') || s.includes('starting') || s.includes('completed')) return 'text-success';
        if (s.includes('no schedule found') || s.includes('not scheduled')) return 'text-muted';
    }
    return '';
}

export function taskStatusBadgeClass(status?: string) {
    const base =
        'inline-flex items-center justify-center px-2 w-full py-0.5 rounded-full text-xs font-semibold whitespace-nowrap';

    if (!status) {
        return `${base} bg-slate-200 text-muted dark:bg-slate-700`;
    }

    const s = status.toLowerCase();

    // Failed / error
    if (s.includes('failed') || s.includes('error')) {
        return `${base} bg-red-100 text-danger dark:bg-red-900/40`;
    }

    // Inactive / disabled
    if (s.includes('inactive') || s.includes('disabled')) {
        return `${base} bg-amber-100 text-warning dark:bg-amber-900/40`;
    }

    if (s.includes('active') && s.includes('pending')) {
        return `${base} bg-emerald-100 text-emerald-800 dark:text-green-500 dark:bg-emerald-900/40`;
    }

    // Active / running / completed
    if (
        s.includes('active') ||
        s.includes('starting') ||
        s.includes('running') ||
        s.includes('completed')
    ) {
        return `${base} bg-emerald-100 text-success dark:bg-emerald-900/40`;
    }

    // Not scheduled
    if (s.includes('no schedule found') || s.includes('not scheduled')) {
        return `${base} bg-slate-200 text-muted dark:bg-slate-700`;
    }

    // Fallback
    return `${base} bg-slate-200 text-muted dark:bg-slate-700`;
}
