<template>
    <Modal @close="closeModal" :isOpen="showSettings" :margin-top="'mt-10'" :width="'w-full max-w-4xl'" :min-width="'min-w-0'"
        :height="'h-min'" :min-height="'min-h-min'" :close-on-background-click="true">
        <template v-slot:title>
            <div class="text-lg font-semibold text-default">
                Scheduler Settings
            </div>
        </template>
        <template v-slot:content>
            <div class="scheduler-settings space-y-6">

                <!-- Log Maintenance Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">Log Maintenance</h4>
                    <p class="text-xs text-muted mb-3">
                        Clean up debug log files used by scheduler tasks. Journal logs (systemd) are managed system-wide.
                    </p>
                    <div class="flex flex-col gap-3">
                        <div class="flex items-center gap-3">
                            <button class="btn btn-danger h-fit" @click="vacuumAllLogs" :disabled="vacuuming">
                                {{ vacuuming ? 'Cleaning...' : 'Clean All Debug Logs' }}
                            </button>
                            <span class="text-xs text-muted">Truncates all scheduler debug log files in /tmp/</span>
                        </div>
                        <div class="flex items-center gap-3">
                            <div class="flex items-center gap-2">
                                <label for="vacuum-days" class="text-sm text-default whitespace-nowrap">Vacuum journal older than</label>
                                <input id="vacuum-days" type="number" v-model.number="vacuumDays" min="1" max="365"
                                    class="w-20 text-default input-textlike bg-default" placeholder="7" />
                                <span class="text-sm text-default">days</span>
                            </div>
                            <button class="btn btn-secondary h-fit" @click="vacuumJournal" :disabled="vacuumingJournal">
                                {{ vacuumingJournal ? 'Vacuuming...' : 'Vacuum Journal' }}
                            </button>
                        </div>
                    </div>
                </div>

                <!-- Notifications Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">Notifications</h4>

                    <!-- cockpit-alerts installed -->
                    <template v-if="alertsInstalled">
                        <p class="text-xs text-muted mb-3">
                            Email notifications are available for task failures and completions via Cockpit Alerts.
                        </p>
                        <div class="flex flex-col gap-3">
                            <div class="flex items-center gap-3">
                                <button class="btn btn-primary h-fit" @click="openAlertsPage">
                                    Open Alerts Settings
                                </button>
                                <span class="text-xs text-muted">Configure email recipients and alert levels</span>
                            </div>
                            <div class="flex items-center gap-3">
                                <button class="btn btn-secondary h-fit" @click="clearBadge">
                                    Clear Error Badge
                                </button>
                                <span class="text-xs text-muted">Removes the badge until a new failure is detected</span>
                            </div>
                        </div>
                    </template>

                    <!-- cockpit-alerts NOT installed -->
                    <template v-else>
                        <p class="text-xs text-muted mb-3">
                            Install <strong>cockpit-alerts</strong> to get email notifications for task failures, completions, and other events.
                        </p>
                        <div class="flex items-center gap-3">
                            <button class="btn btn-primary h-fit" @click="installAlerts" :disabled="installingAlerts">
                                {{ installingAlerts ? 'Installing...' : 'Install cockpit-alerts' }}
                            </button>
                            <span v-if="installAlertsError" class="text-xs text-danger">{{ installAlertsError }}</span>
                        </div>
                        <div class="flex items-center gap-3 mt-3">
                            <button class="btn btn-secondary h-fit" @click="clearBadge">
                                Clear Error Badge
                            </button>
                            <span class="text-xs text-muted">Removes the badge until a new failure is detected</span>
                        </div>
                    </template>
                </div>

                <!-- Retry Settings Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">Retry on Failure</h4>
                    <p class="text-xs text-muted mb-3">
                        Control how quickly failed tasks are retried and how many attempts are allowed.
                        Changes apply to new tasks immediately. Use "Apply to Existing" to update all current tasks.
                    </p>
                    <div class="flex flex-col gap-3">
                        <div class="flex items-center gap-3">
                            <label for="retry-delay" class="text-sm text-default whitespace-nowrap w-44">Retry Delay</label>
                            <input id="retry-delay" type="number" v-model.number="retrySettings.restart_sec" min="1" max="300"
                                class="w-20 text-default input-textlike bg-default" />
                            <span class="text-sm text-muted">seconds</span>
                        </div>
                        <div class="flex items-center gap-3">
                            <label for="max-attempts" class="text-sm text-default whitespace-nowrap w-44">Max Attempts</label>
                            <input id="max-attempts" type="number" v-model.number="retrySettings.start_limit_burst" min="1" max="10"
                                class="w-20 text-default input-textlike bg-default" />
                            <span class="text-sm text-muted">attempts (including first run)</span>
                        </div>
                        <div class="flex items-center gap-3 mt-2">
                            <button class="btn btn-primary h-fit" @click="saveRetrySettings" :disabled="savingRetry">
                                {{ savingRetry ? 'Saving...' : 'Save' }}
                            </button>
                            <button class="btn btn-secondary h-fit" @click="migrateRetrySettings" :disabled="migratingRetry">
                                {{ migratingRetry ? 'Applying...' : 'Apply to Existing Tasks' }}
                            </button>
                        </div>
                        <p v-if="retryMigrateResult" class="text-xs text-success">{{ retryMigrateResult }}</p>
                    </div>
                </div>

                <!-- Concurrency Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">SSH Connection Concurrency</h4>
                    <p class="text-xs text-muted mb-3">
                        Limits how many tasks (replication, rsync) may be connected to/transferring with
                        the same destination host at once. Tasks beyond this limit wait for a free slot
                        instead of racing each other for SSH connections — avoids the "several tasks
                        starting simultaneously fail to connect" problem on bursty schedules.
                    </p>
                    <div class="flex flex-col gap-3">
                        <div class="flex items-center gap-3">
                            <label for="max-concurrent-per-host" class="text-sm text-default whitespace-nowrap w-44">Max Concurrent per Host</label>
                            <input id="max-concurrent-per-host" type="number" v-model.number="concurrencySettings.max_concurrent_per_host" min="0" max="50"
                                class="w-20 text-default input-textlike bg-default" />
                            <span class="text-sm text-muted">0 = unlimited</span>
                        </div>
                        <div class="flex items-center gap-3 mt-2">
                            <button class="btn btn-primary h-fit" @click="saveConcurrencySettings" :disabled="savingConcurrency">
                                {{ savingConcurrency ? 'Saving...' : 'Save' }}
                            </button>
                        </div>
                    </div>
                </div>

                <!-- Polling Settings Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">Live Status Polling</h4>
                    <p class="text-xs text-muted mb-3">
                        Control how often the UI refreshes task status and detailed progress.
                        Higher values reduce system load when many tasks exist.
                    </p>
                    <div class="flex flex-col gap-3">
                        <div class="flex items-center gap-3">
                            <label for="status-poll-interval" class="text-sm text-default whitespace-nowrap w-44">Status Poll Interval</label>
                            <input id="status-poll-interval" type="number" v-model.number="pollSettings.status_poll_ms" min="1000" max="600000" step="500"
                                class="w-28 text-default input-textlike bg-default" />
                            <span class="text-sm text-muted">ms</span>
                        </div>
                        <div class="flex items-center gap-3">
                            <label for="progress-poll-interval" class="text-sm text-default whitespace-nowrap w-44">Progress Poll Interval</label>
                            <input id="progress-poll-interval" type="number" v-model.number="pollSettings.progress_poll_ms" min="1000" max="600000" step="500"
                                class="w-28 text-default input-textlike bg-default" />
                            <span class="text-sm text-muted">ms</span>
                        </div>
                        <div class="flex items-center gap-3 mt-2">
                            <button class="btn btn-primary h-fit" @click="savePollSettings" :disabled="savingPollSettings">
                                {{ savingPollSettings ? 'Saving...' : 'Save Polling Settings' }}
                            </button>
                        </div>
                        <div class="flex flex-wrap items-center gap-2 mt-2">
                            <span class="text-xs text-muted mr-1">Presets:</span>
                            <button class="btn btn-secondary h-fit text-xs" @click="applyPollingPreset('responsive')" :disabled="savingPollSettings">
                                Responsive
                            </button>
                            <button class="btn btn-secondary h-fit text-xs" @click="applyPollingPreset('balanced')" :disabled="savingPollSettings">
                                Balanced
                            </button>
                            <button class="btn btn-secondary h-fit text-xs" @click="applyPollingPreset('lowLoad')" :disabled="savingPollSettings">
                                Very Low Load
                            </button>
                        </div>
                        <p class="text-xs text-muted">
                            Responsive: 5s / 10s. Balanced: 15s / 30s. Very Low Load: 30s / 60s.
                        </p>
                    </div>
                </div>

                <!-- Backup & Restore Section -->
                <div class="border border-default rounded-md p-4 bg-accent">
                    <h4 class="text-sm font-semibold text-default mb-3">Backup & Restore</h4>
                    <p class="text-xs text-muted mb-3">
                        Export all task configurations to a JSON file for backup. Import a previously exported backup to restore tasks.
                        Existing tasks with the same name will be skipped during import.
                    </p>
                    <div class="flex flex-col gap-3">
                        <div class="flex items-center gap-3">
                            <button class="btn btn-primary h-fit inline-flex items-center gap-2" @click="exportTasks" :disabled="busy">
                                <svg v-if="exporting" class="animate-spin h-4 w-4" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                                    <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                                    <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
                                </svg>
                                {{ exporting ? 'Exporting...' : 'Export All Tasks' }}
                            </button>
                            <span class="text-xs text-muted">Download task configurations as a JSON backup file</span>
                        </div>
                        <div class="flex items-center gap-3">
                            <label class="btn btn-secondary h-fit inline-flex items-center gap-2" :class="{ 'opacity-50 pointer-events-none': busy }">
                                <svg v-if="importing" class="animate-spin h-4 w-4" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                                    <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                                    <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
                                </svg>
                                {{ importing ? 'Importing...' : 'Import Tasks' }}
                                <input type="file" accept=".json" class="hidden" @change="handleImportFile"
                                    :disabled="busy" ref="fileInput" />
                            </label>
                            <span class="text-xs text-muted">Upload a JSON backup file to restore task configurations</span>
                        </div>
                        <div v-if="importResult" class="border border-default rounded-md p-3 bg-well text-sm">
                            <p v-if="importResult.imported.length" class="text-success">
                                Imported: {{ importResult.imported.join(', ') }}
                            </p>
                            <p v-if="importResult.renamed.length" class="text-blue-500">
                                Renamed (config differs): {{ importResult.renamed.join(', ') }}
                            </p>
                            <p v-if="importResult.skipped.length" class="text-warning">
                                Skipped (identical): {{ importResult.skipped.join(', ') }}
                            </p>
                            <p v-if="importResult.errors.length" class="text-danger">
                                Errors: {{ importResult.errors.join('; ') }}
                            </p>
                        </div>
                    </div>
                </div>


            </div>
        </template>
        <template v-slot:footer>
            <div class="w-full">
                <div class="button-group-row w-full justify-between">
                    <button @click.stop="closeModal" class="btn btn-danger h-fit">Close</button>
                </div>
            </div>
        </template>
    </Modal>

    <div v-if="showVacuumConfirmation">
        <component :is="confirmationComponent" @close="showVacuumConfirmation = false"
            :showFlag="showVacuumConfirmation" :title="confirmationTitle"
            :message="confirmationMessage"
            :confirmYes="confirmationYes" :confirmNo="confirmationNo" :operation="confirmationOperation"
            :operating="confirmationOperating" />
    </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue';
import Modal from '../common/Modal.vue';
import { pushNotification, Notification } from '@45drives/houston-common-ui';
import { injectWithCheck } from '../../composables/utility';
import { schedulerInjectionKey, loadingInjectionKey } from '../../keys/injection-keys';
import { TaskExecutionLog } from '../../models/TaskLog';
import { runCommand } from '../../models/Scheduler';

interface SchedulerSettingsProps {
    showSettings: boolean;
}

const props = defineProps<SchedulerSettingsProps>();
const emit = defineEmits(['close', 'update:showSettings', 'clearBadge', 'pollSettingsSaved']);

const myScheduler = injectWithCheck(schedulerInjectionKey, "scheduler not provided!");
const myTaskLog = new TaskExecutionLog([]);
const loading = injectWithCheck(loadingInjectionKey, "loading not provided!");

const vacuuming = ref(false);
const vacuumingJournal = ref(false);
const vacuumDays = ref(7);
const exporting = ref(false);
const importing = ref(false);
const importResult = ref<{ imported: string[]; skipped: string[]; renamed: string[]; errors: string[] } | null>(null);
const fileInput = ref<HTMLInputElement>();
const busy = computed(() => exporting.value || importing.value);

// --- Notifications / cockpit-alerts ---
const alertsInstalled = ref(false);
const installingAlerts = ref(false);
const installAlertsError = ref('');
const packageManager = ref<'dnf' | 'apt'>('dnf');

async function detectAlerts() {
    // Check if cockpit-alerts is installed
    try {
        await runCommand(['test', '-d', '/usr/share/cockpit/alerts']);
        alertsInstalled.value = true;
        return;
    } catch { /* not found */ }
    try {
        await runCommand(['dnf', 'list', 'installed', 'cockpit-alerts']);
        alertsInstalled.value = true;
        return;
    } catch { /* not RPM or not installed */ }
    try {
        await runCommand(['dpkg', '-l', 'cockpit-alerts']);
        alertsInstalled.value = true;
        return;
    } catch { /* not installed */ }
    alertsInstalled.value = false;

    // Detect package manager for install button
    try {
        await runCommand(['which', 'apt']);
        packageManager.value = 'apt';
    } catch {
        packageManager.value = 'dnf';
    }
}

function openAlertsPage() {
    const cockpit = (window as any).cockpit;
    if (cockpit?.jump) {
        cockpit.jump('/alerts');
    } else {
        window.open('/cockpit/@localhost/alerts/index.html', '_blank');
    }
}

async function installAlerts() {
    installingAlerts.value = true;
    installAlertsError.value = '';
    try {
        const cmd = packageManager.value === 'apt'
            ? ['apt', 'install', '-y', 'cockpit-alerts']
            : ['dnf', 'install', '-y', 'cockpit-alerts'];
        await runCommand(cmd, { superuser: 'require' });
        alertsInstalled.value = true;
        pushNotification(new Notification('Installed', 'cockpit-alerts installed successfully. Restart Cockpit to activate.', 'success', 5000));
    } catch (e: any) {
        installAlertsError.value = e?.message || String(e);
        pushNotification(new Notification('Install Failed', installAlertsError.value, 'error', 8000));
    } finally {
        installingAlerts.value = false;
    }
}

const showVacuumConfirmation = ref(false);
const confirmationComponent = ref();
const confirmationTitle = ref('');
const confirmationMessage = ref('');
const confirmationYes = ref<() => Promise<void>>(async () => {});
const confirmationNo = ref<() => Promise<void>>(async () => {});
const confirmationOperation = ref('');
const confirmationOperating = computed(() => vacuuming.value || vacuumingJournal.value);

onMounted(() => {
    detectAlerts();
    loadSchedulerSettings();
});

function closeModal() {
    emit('update:showSettings', false);
    emit('close');
}

function clearBadge() {
    emit('clearBadge');
    pushNotification(new Notification('Badge Cleared', 'Error badge has been cleared.', 'success', 3000));
}

async function showConfirmation(title: string, message: string, operation: string, onConfirm: () => Promise<void>) {
    const module = await import('../common/ConfirmationDialog.vue');
    confirmationComponent.value = module.default;
    confirmationTitle.value = title;
    confirmationMessage.value = message;
    confirmationOperation.value = operation;
    confirmationYes.value = onConfirm;
    confirmationNo.value = async () => { showVacuumConfirmation.value = false; };
    showVacuumConfirmation.value = true;
}

async function vacuumAllLogs() {
    await showConfirmation(
        'Clean All Debug Logs',
        'Are you sure you want to truncate all scheduler debug log files?',
        'cleaning',
        async () => {
            vacuuming.value = true;
            try {
                const result = await myTaskLog.vacuumAllSchedulerLogs(0);
                if (result.success) {
                    pushNotification(new Notification('Logs Cleaned', result.message, 'success', 5000));
                } else {
                    pushNotification(new Notification('Clean Failed', result.message, 'error', 5000));
                }
            } finally {
                vacuuming.value = false;
                showVacuumConfirmation.value = false;
            }
        }
    );
}

async function vacuumJournal() {
    if (vacuumDays.value < 1) {
        pushNotification(new Notification('Invalid Input', 'Days must be at least 1.', 'error', 4000));
        return;
    }
    await showConfirmation(
        'Vacuum Journal',
        `Are you sure you want to vacuum journal entries older than ${vacuumDays.value} day(s)?`,
        'vacuuming',
        async () => {
            vacuumingJournal.value = true;
            try {
                const result = await myTaskLog.vacuumAllSchedulerLogs(vacuumDays.value);
                if (result.success) {
                    pushNotification(new Notification('Journal Vacuumed', result.message, 'success', 5000));
                } else {
                    pushNotification(new Notification('Vacuum Failed', result.message, 'error', 5000));
                }
            } finally {
                vacuumingJournal.value = false;
                showVacuumConfirmation.value = false;
            }
        }
    );
}

async function exportTasks() {
    exporting.value = true;
    try {
        const json = await myScheduler.exportTasks();
        const blob = new Blob([json], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        const date = new Date().toISOString().slice(0, 10);
        a.download = `scheduler-backup-${date}.json`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        pushNotification(new Notification('Export Complete', `Exported ${myScheduler.taskInstances.length} task(s).`, 'success', 5000));
    } catch (e) {
        pushNotification(new Notification('Export Failed', String(e), 'error', 5000));
    } finally {
        exporting.value = false;
    }
}

async function handleImportFile(event: Event) {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;

    importing.value = true;
    importResult.value = null;

    try {
        const text = await file.text();
        const result = await myScheduler.importTasks(text);
        importResult.value = result;

        if (result.imported.length > 0) {
            pushNotification(new Notification('Import Complete', `Imported ${result.imported.length} task(s).`, 'success', 5000));
            loading.value = true;
            try { await myScheduler.loadTaskInstances(); } finally { loading.value = false; }
        }

        if (result.errors.length > 0) {
            pushNotification(new Notification('Import Errors', result.errors.join('; '), 'error', 8000));
        }
    } catch (e) {
        pushNotification(new Notification('Import Failed', String(e), 'error', 5000));
    } finally {
        importing.value = false;
        // Reset file input so the same file can be selected again
        if (fileInput.value) fileInput.value.value = '';
    }
}

// --- Retry Settings ---
const MIGRATE_SCRIPT = '/opt/45drives/houston/scheduler/scripts/migrate-retry-settings.py';

const retrySettings = ref({
    restart_sec: 5,
    start_limit_burst: 3,
});
const concurrencySettings = ref({
    max_concurrent_per_host: 3,
});
const pollSettings = ref({
    status_poll_ms: 5000,
    progress_poll_ms: 10000,
});
const savingRetry = ref(false);
const migratingRetry = ref(false);
const savingConcurrency = ref(false);
const savingPollSettings = ref(false);
const retryMigrateResult = ref('');

type PollPreset = 'responsive' | 'balanced' | 'lowLoad';

async function loadSchedulerSettings() {
    try {
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--get'], { superuser: 'try' });
        const parsed = JSON.parse(stdout.trim());
        retrySettings.value = { ...retrySettings.value, ...parsed };
        concurrencySettings.value = {
            max_concurrent_per_host: Math.max(0, Number(parsed?.max_concurrent_per_host ?? concurrencySettings.value.max_concurrent_per_host)),
        };
        pollSettings.value = {
            status_poll_ms: Math.max(1000, Number(parsed?.ui_status_poll_ms ?? pollSettings.value.status_poll_ms)),
            progress_poll_ms: Math.max(1000, Number(parsed?.ui_progress_poll_ms ?? pollSettings.value.progress_poll_ms)),
        };
    } catch {
        // Use defaults silently
    }
}

async function saveRetrySettings() {
    savingRetry.value = true;
    retryMigrateResult.value = '';
    try {
        const payload = JSON.stringify(retrySettings.value);
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--set', payload], { superuser: 'require' });
        const result = JSON.parse(stdout.trim());
        if (result.success) {
            pushNotification(new Notification('Retry Settings Saved', 'New tasks will use these settings.', 'success', 4000));
        }
    } catch (e: any) {
        pushNotification(new Notification('Save Failed', e?.message || String(e), 'error', 5000));
    } finally {
        savingRetry.value = false;
    }
}

async function saveConcurrencySettings() {
    savingConcurrency.value = true;
    try {
        const payload = JSON.stringify({
            max_concurrent_per_host: Math.max(0, Number(concurrencySettings.value.max_concurrent_per_host || 0)),
        });
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--set', payload], { superuser: 'require' });
        const result = JSON.parse(stdout.trim());
        if (result.success) {
            concurrencySettings.value.max_concurrent_per_host = Number(result?.settings?.max_concurrent_per_host ?? concurrencySettings.value.max_concurrent_per_host);
            pushNotification(new Notification('Concurrency Settings Saved', 'Tasks will use this limit on their next connection attempt.', 'success', 4000));
        }
    } catch (e: any) {
        pushNotification(new Notification('Save Failed', e?.message || String(e), 'error', 5000));
    } finally {
        savingConcurrency.value = false;
    }
}

async function savePollSettings() {
    savingPollSettings.value = true;
    try {
        const payload = JSON.stringify({
            ui_status_poll_ms: Math.max(1000, Number(pollSettings.value.status_poll_ms || 5000)),
            ui_progress_poll_ms: Math.max(1000, Number(pollSettings.value.progress_poll_ms || 10000)),
        });
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--set', payload], { superuser: 'require' });
        const result = JSON.parse(stdout.trim());
        if (result.success) {
            pollSettings.value = {
                status_poll_ms: Number(result?.settings?.ui_status_poll_ms ?? pollSettings.value.status_poll_ms),
                progress_poll_ms: Number(result?.settings?.ui_progress_poll_ms ?? pollSettings.value.progress_poll_ms),
            };
            emit('pollSettingsSaved', {
                statusPollMs: pollSettings.value.status_poll_ms,
                progressPollMs: pollSettings.value.progress_poll_ms,
            });
            pushNotification(new Notification('Polling Settings Saved', 'Live polling intervals were updated.', 'success', 4000));
        }
    } catch (e: any) {
        pushNotification(new Notification('Save Failed', e?.message || String(e), 'error', 5000));
    } finally {
        savingPollSettings.value = false;
    }
}

function applyPollingPreset(preset: PollPreset) {
    if (preset === 'responsive') {
        pollSettings.value = {
            status_poll_ms: 5000,
            progress_poll_ms: 10000,
        };
        return;
    }
    if (preset === 'balanced') {
        pollSettings.value = {
            status_poll_ms: 15000,
            progress_poll_ms: 30000,
        };
        return;
    }
    pollSettings.value = {
        status_poll_ms: 30000,
        progress_poll_ms: 60000,
    };
}

async function migrateRetrySettings() {
    migratingRetry.value = true;
    retryMigrateResult.value = '';
    try {
        // Save first to ensure config is up to date
        const payload = JSON.stringify(retrySettings.value);
        await runCommand(['python3', MIGRATE_SCRIPT, '--set', payload], { superuser: 'require' });
        // Then migrate
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--migrate'], { superuser: 'require' });
        const result = JSON.parse(stdout.trim());
        if (result.success) {
            retryMigrateResult.value = `Updated ${result.patched} of ${result.total} service file(s).`;
            pushNotification(new Notification('Migration Complete', retryMigrateResult.value, 'success', 5000));
        }
    } catch (e: any) {
        pushNotification(new Notification('Migration Failed', e?.message || String(e), 'error', 5000));
    } finally {
        migratingRetry.value = false;
    }
}
</script>
