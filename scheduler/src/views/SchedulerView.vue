<template>
    <div>
        <div class="flex flex-wrap justify-between items-center gap-3">
            <div class="text-left min-w-0">
                <p class="mt-4 text-medium text-default">
                    All tasks currently configured on the system are listed here.
                </p>
            </div>
            <div class="flex flex-wrap items-end gap-3 min-w-0">
                <div>
                    <label for="task-name-filter" class="block text-sm font-medium leading-6 text-default">Filter By Name</label>
                    <input id="task-name-filter" type="text" v-model="searchItem"
                        class="text-default bg-default block w-full min-w-[200px] input-textlike sm:text-sm" placeholder="Search..." />
                </div>
                <button @click="refreshBtn()" class="btn btn-secondary h-fit" aria-label="Refresh tasks">
                    <ArrowPathIcon class="w-5 h-5 m-0.5" />
                </button>
                <button v-if="!deleteMode" @click="addTaskBtn()" class="btn btn-primary h-fit whitespace-nowrap">Add New Task</button>
                <button v-if="!deleteMode" @click="enterDeleteMode()" class="btn btn-danger h-fit whitespace-nowrap"
                    :disabled="taskInstances.length === 0">Delete Tasks</button>
                <template v-if="deleteMode">
                    <button @click="confirmBatchDelete()" class="btn btn-danger h-fit whitespace-nowrap"
                        :disabled="selectedForDelete.size === 0 || batchDeleting">
                        {{ batchDeleting ? `Deleting (${batchDeleteProgress}/${selectedForDelete.size})...` : `Confirm Delete (${selectedForDelete.size})` }}
                    </button>
                    <button @click="exitDeleteMode()" class="btn btn-secondary h-fit whitespace-nowrap" :disabled="batchDeleting">Cancel</button>
                </template>
                <button @click="settingsBtn()" class="btn btn-secondary h-fit" title="Scheduler Settings" aria-label="Scheduler Settings">
                    <Cog6ToothIcon class="w-5 h-5 m-0.5" />
                </button>
            </div>
        </div>

        <div class="my-4 flow-root">
            <div class="-mx-4 overflow-x-auto sm:-mx-6 lg:-mx-8">
                <div class="inline-block min-w-full py-2 align-middle sm:px-6 lg:px-8 overflow-x-auto">
                    <div v-if="loading" class="flex items-center justify-center">
                        <CustomLoadingSpinner :width="'w-32'" :height="'h-32'" :baseColor="'text-gray-200'"
                            :fillColor="'fill-gray-500'" />
                    </div>
                    <div v-else-if="taskInstances.length === 0"
                        class="min-w-full min-h-full items-center text-center bg-well">
                        <h2>No Tasks Found</h2>
                    </div>
                    <div v-else class="relative">
                        <div class="overflow-x-auto">
                            <table class="min-w-[48rem] w-full divide-y divide-default">
                                <thead class="bg-well">
                                    <tr class="border border-default border-collapse grid w-full"
                                        :style="{ 'grid-template-columns': deleteMode ? 'minmax(0,auto) minmax(0,3fr) minmax(7rem,1.25fr) minmax(0,2.5fr) minmax(7rem,1fr) minmax(8rem,1.5fr)' : 'minmax(0,3fr) minmax(7rem,1.25fr) minmax(0,2.5fr) minmax(7rem,1fr) minmax(8rem,1.5fr)' }">
                                        <th v-if="deleteMode" scope="col"
                                            class="px-3 py-3.5 text-center text-sm font-semibold text-default border border-default border-collapse">
                                            <input type="checkbox" :checked="allSelected" @change="toggleSelectAll" aria-label="Select all tasks for deletion"
                                                class="h-4 w-4 rounded border-gray-300 text-red-600 focus:ring-red-500 cursor-pointer" />
                                        </th>
                                        <th scope="col"
                                            class="px-3 py-3.5 text-left text-sm font-semibold text-default border border-default border-collapse">
                                            <button @click="sortBy('name')"
                                                class="flex w-full justify-between whitespace-nowrap">
                                                Task Name
                                                <BarsArrowDownIcon class="ml-1 aspect-square w-5 h-5 text-muted"
                                                    v-if="sort.field === 'name' && sortMode == 'desc'" />
                                                <BarsArrowUpIcon class="ml-1 aspect-square w-5 h-5 text-muted"
                                                    v-else-if="sort.field === 'name' && sortMode == 'asc'" />
                                                <Bars3Icon class="ml-1 aspect-square w-5 h-5 text-muted" v-else />
                                            </button>
                                        </th>
                                        <th scope="col"
                                            class="px-3 py-3.5 text-left text-sm font-semibold text-default border border-default border-collapse">
                                            Status
                                        </th>
                                        <th scope="col"
                                            class="px-3 py-3.5 text-left text-sm font-semibold text-default border border-default border-collapse">
                                            Last Run
                                        </th>
                                        <th scope="col"
                                            class="px-3 py-3.5 text-left text-sm font-semibold text-default border border-default border-collapse">
                                            Scheduled
                                        </th>
                                        <th scope="col"
                                            class="px-3 py-3.5 text-left text-sm font-semibold text-default border border-default border-collapse">
                                            Details
                                        </th>
                                    </tr>
                                </thead>
                                <tbody class="bg-accent">
                                    <TaskInstanceTableRow v-for="(taskInstance, index) in filteredAndSortedTasks"
                                        :key="taskInstance.name" :task="taskInstance"
                                        :isExpanded="expandedTaskName === taskInstance.name"
                                        :deleteMode="deleteMode"
                                        :selected="selectedForDelete.has(taskInstance.name)"
                                        :globalStatus="globalLive.statusFor(taskInstance)"
                                        :globalLastRun="globalLive.lastRunFor(taskInstance)"
                                        @update:selected="(val) => toggleTaskSelection(taskInstance.name, val)"
                                        @runTask="(task) => runTaskBtn(taskInstance, index)"
                                        @dryRunTask="(task) => dryRunTaskBtn(taskInstance, index)"
                                        @resumeTask="(task) => resumeTaskBtn(taskInstance, index)"
                                        @stopTask="(task) => stopTaskBtn(taskInstance, index)"
                                        @editTask="(task) => editTaskBtn(task)"
                                        @manageSchedule="(task) => manageScheduleBtn(task)"
                                        @removeTask="(task) => removeTaskBtn(task)"
                                        @viewLogs="(task) => viewLogsBtn(task)" @toggleDetails="toggleDetails"
                                        @viewNotes="(task) => viewNotesBtn(task)" ref="taskTableRow"
                                        :attr="taskInstance" />
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div v-if="showTaskWizard">
        <component :is="addTaskComponent" :id-key="'add-task-modal'" @manageSchedule="addScheduleHandler" />
    </div>

    <div v-if="showEditTaskWizard">
        <component :is="editTaskComponent" :id-key="'edit-task-modal'" :task="selectedTask!" />
    </div>

    <div v-if="showThisScheduleWizard">
        <component :is="scheduleWizardComponent" @close="updateShowThisScheduleWizardComponent" :task="selectedTask"
            :mode="scheduleMode" />
    </div>

    <!-- <Modal :show="showNewScheduleWizard" v-on:click-outside="showNewScheduleComponent">
        <CalendarConfig title="New Schedule" :show="showNewScheduleWizard" @close="showNewScheduleComponent"/>
    </Modal> -->

    <div v-if="showRunNowPrompt">
        <component :is="runNowDialog" @close="updateShowRunNowPrompt" :showFlag="showRunNowPrompt" :title="'Run Task'"
            :message="'Do you wish to run this task now?'" :confirmYes="runNowYes" :confirmNo="runNowNo"
            :operating="running" :operation="'starting'" />
    </div>

    <div v-if="showStopNowPrompt">
        <component :is="stopNowDialog" @close="updateShowStopNowPrompt" :showFlag="showStopNowPrompt"
            :title="'Stop Task'" :message="'Do you wish to stop this task now?'" :confirmYes="stopNowYes"
            :confirmNo="stopNowNo" :operating="stopping" :operation="'stopping'" />
    </div>

    <div v-if="showBatchDeletePrompt">
        <component :is="batchDeleteDialog" @close="updateShowBatchDeletePrompt" :showFlag="showBatchDeletePrompt"
            :title="'Delete Selected Tasks'"
            :message="`Are you sure you want to delete ${selectedForDelete.size} task${selectedForDelete.size > 1 ? 's' : ''}? This will stop and remove each task.`"
            :confirmYes="batchDeleteYes" :confirmNo="batchDeleteNo"
            :operating="batchDeleting" :operation="'deleting'" />
    </div>

    <div v-if="showRemoveTaskPrompt">
        <component :is="removeTaskDialog" @close="updateShowRemoveTaskPrompt" :showFlag="showRemoveTaskPrompt"
            :title="'Remove Task'" :message="'Are you sure you want to remove this task?'" :confirmYes="removeTaskYes"
            :confirmNo="removeTaskNo" :operating="removing" :operation="'removing'" />
    </div>

    <div v-if="showNotesPrompt">
        <component :is="viewNotesComponent" :id-key="'view-notes-task-modal'" :task="selectedTask" />
    </div>

    <div v-if="showLogView">
        <component :is="logViewComponent" @close="updateShowLogViewComponent" :task="selectedTask" />
    </div>

    <div v-if="showSettings">
        <component :is="settingsComponent" :showSettings="showSettings" @close="showSettings = false"
            @update:showSettings="(val) => showSettings = val" @clearBadge="clearErrorBadge"
            @pollSettingsSaved="(payload) => applyPollingSettings(payload?.statusPollMs, payload?.progressPollMs)" />
    </div>

</template>

<script setup lang="ts">
import "@45drives/houston-common-css/src/index.css";
import { computed, ref, provide, onMounted, onUnmounted, watch } from 'vue';
import { ArrowPathIcon, Bars3Icon, BarsArrowDownIcon, BarsArrowUpIcon, Cog6ToothIcon } from '@heroicons/vue/24/outline';
import CustomLoadingSpinner from "../components/common/CustomLoadingSpinner.vue";
import TaskInstanceTableRow from '../components/table/TaskInstanceTableRow.vue';
import { TaskExecutionLog } from '../models/TaskLog';
import { pushNotification, Notification } from '@45drives/houston-common-ui';
import { loadingInjectionKey, schedulerInjectionKey, taskInstancesInjectionKey } from '../keys/injection-keys';
import { injectWithCheck } from '../composables/utility'
import { useLiveTaskStatus } from '../composables/useLiveTaskStatus';
import { failureNotificationText } from '../composables/taskFailureReason';
import { runCommand } from '../models/Scheduler';

const taskInstances = injectWithCheck(taskInstancesInjectionKey, "taskInstances not provided!");
const loading = injectWithCheck(loadingInjectionKey, "loading not provided!");
const myScheduler = injectWithCheck(schedulerInjectionKey, "scheduler not provided!");
const myTaskLog = new TaskExecutionLog([]);
const selectedTask = ref<TaskInstanceType>();
const selectedRowIndex = ref<number | null>(null);
const taskTableRow = ref<Array<typeof TaskInstanceTableRow>>([]);

/* ── Global failure monitoring + cockpit nav badge ── */
const badgeManuallyCleared = ref(false);

function updateCockpitBadge(count: number) {
    try {
        const cockpit = (window as any).cockpit;
        if (!cockpit?.transport?.control) return;
        cockpit.transport.control('notify', {
            page_status: count > 0
                ? { type: 'error', title: `${count} failed task${count > 1 ? 's' : ''}` }
                : null,
        });
    } catch (e) {
        console.debug('Could not update cockpit page_status badge:', e);
    }
}

function clearErrorBadge() {
    badgeManuallyCleared.value = true;
    updateCockpitBadge(0);
}

const MIGRATE_SCRIPT = '/opt/45drives/houston/scheduler/scripts/migrate-retry-settings.py';
const statusPollMs = ref(5000);
const progressPollMs = ref(10000);

async function loadPollingSettings() {
    try {
        const { stdout } = await runCommand(['python3', MIGRATE_SCRIPT, '--get'], { superuser: 'try' });
        const parsed = JSON.parse((stdout || '').trim());
        statusPollMs.value = Math.max(1000, Number(parsed?.ui_status_poll_ms ?? statusPollMs.value));
        progressPollMs.value = Math.max(1000, Number(parsed?.ui_progress_poll_ms ?? progressPollMs.value));
    } catch {
        // Use defaults silently
    }
}

function applyPollingSettings(statusMs?: number, progressMs?: number) {
    statusPollMs.value = Math.max(1000, Number(statusMs ?? statusPollMs.value));
    progressPollMs.value = Math.max(1000, Number(progressMs ?? progressPollMs.value));
    globalLive.stop();
    globalLive.start();
}

const globalLive = useLiveTaskStatus(taskInstances, myScheduler, myTaskLog, {
    intervalMs: () => statusPollMs.value,
    progressIntervalMs: () => progressPollMs.value,
    onFailure: (task, statusText) => {
        // First failure detection via polling.
        // Only show "Retrying" when the status explicitly indicates an active
        // restart cycle.
        // Skip if a manual Run Now is handling this task's notifications
        if (task?.name && task.name === manualRunTaskName.value) return;
        badgeManuallyCleared.value = false;
        const name = task?.name ?? 'Unknown task';
        const retrying = String(statusText || '').toLowerCase().includes('restarting');
        pushNotification(
            new Notification(
                retrying ? 'Task Failed — Retrying' : 'Task Failed',
                retrying
                    ? `Task "${name}" has failed. Retrying...`
                    : `Task "${name}" has failed.`,
                retrying ? 'warning' : 'error',
                8000
            )
        );
        updateCockpitBadge(globalLive.failedCount());
    },
});

// Subscribe to Houston D-Bus signals for the final failure notification.
// When the monitor sends the definitive "scheduler_task_failure" after all retries
// are exhausted, it goes through houston-notify → ForwardMessage → DB + email + signal.
// We catch the signal here and show the final toast with retry count.
let houstonDbusClient: any = null;

function initHoustonDbusSubscription() {
    const cockpit = (window as any).cockpit;
    if (!cockpit?.dbus) return;
    try {
        houstonDbusClient = cockpit.dbus('org._45drives.Houston', { bus: 'system' });
        houstonDbusClient.subscribe(
            { interface: 'org._45drives.Houston', member: 'Message' },
            (_path: string, _iface: string, _signal: string, args: any[]) => {
                try {
                    const msg = typeof args[0] === 'string' ? JSON.parse(args[0]) : args[0];
                    const event = msg?.event;
                    const taskName = msg?.taskName ?? 'Unknown task';

                    if (event === 'scheduler_task_failure') {
                        // Skip if Run Now is handling this task's notifications
                        if (taskName === manualRunTaskName.value) return;
                        const retries = msg?.retryCount ?? 0;
                        const retryText = retries > 0
                            ? ` after ${retries} ${retries === 1 ? 'retry' : 'retries'}`
                            : '';
                        const reason = typeof msg?.reason === 'string' ? msg.reason : '';
                        pushNotification(
                            new Notification(
                                'Task Failed',
                                reason
                                    ? `Task "${taskName}" has failed${retryText}: ${reason}`
                                    : `Task "${taskName}" has failed${retryText}.`,
                                'error',
                                10000
                            )
                        );
                    }
                } catch (e) {
                    console.debug('[SchedulerView] Error parsing Houston D-Bus signal:', e);
                }
            }
        );
    } catch (e) {
        console.debug('[SchedulerView] Could not subscribe to Houston D-Bus:', e);
    }
}

// Keep cockpit badge in sync whenever statuses change
watch(globalLive.statusMap, () => {
    if (!badgeManuallyCleared.value) {
        updateCockpitBadge(globalLive.failedCount());
    }
}, { deep: true });

onMounted(async () => {
    await loadPollingSettings();
    globalLive.start();
    initHoustonDbusSubscription();
});

onUnmounted(() => {
    globalLive.stop();
    if (houstonDbusClient) {
        try { houstonDbusClient.close(); } catch {}
        houstonDbusClient = null;
    }
    // Clear badge when leaving the page
    updateCockpitBadge(0);
});

async function updateStatusAndTime(task: TaskInstanceType, rowIndex: number) {
    const target = taskTableRow.value[rowIndex];
    await target.updateTaskStatus(task);
    await target.fetchLatestLog(task);
}

/* Refresh Display */
async function refreshBtn() {
    loading.value = true;
    await myScheduler.loadTaskInstances();
    loading.value = false;
}

const expandedTaskName = ref(null);
function toggleDetails(taskName) {
    expandedTaskName.value = expandedTaskName.value === taskName ? null : taskName;
}

/* Add New Task */
const showTaskWizard = ref(false);
async function addTaskBtn() {
    await loadAddTaskComponent();
    showTaskWizard.value = true;
}
const addTaskComponent = ref();
async function loadAddTaskComponent() {
    const module = await import('../components/modals/AddTask.vue');
    addTaskComponent.value = module.default;
}


/* Edit Task */
const showEditTaskWizard = ref(false)
async function editTaskBtn(task) {
    selectedTask.value = task;
    await loadEditTaskComponent();
    showEditTaskWizard.value = true;
}
const editTaskComponent = ref();
async function loadEditTaskComponent() {
    const module = await import('../components/modals/EditTask.vue');
    editTaskComponent.value = module.default;
}



/* Generic loading function for Confirmation Dialogs */
async function loadConfirmationDialog(dialogRef) {
    const module = await import('../components/common/ConfirmationDialog.vue');
    dialogRef.value = module.default;
}
/* Task Notes View*/
const showNotesPrompt = ref(false);

async function viewNotesBtn(task){
    selectedTask.value = task;
    console.log("viewNotesBtn triggered with task:", task);
    await loadViewNotesComponent();
    showNotesPrompt.value = true
}

const viewNotesComponent = ref()

async function loadViewNotesComponent(){
    console.log('load ViewNotes Component triggered in scheduler view');

    const module = await import('../components/modals/Notes.vue')
    viewNotesComponent.value = module.default;
}


/* Run Task Now */
const showRunNowPrompt = ref(false);
const runNowDialog = ref();
const running = ref(false);
const manualRunTaskName = ref<string | null>(null);
// systemd records a stopped service as successful, so a stopped manual run must not report its exit status.
const stoppedByUser = new Set<string>();

function runTaskBtn(task, rowIndex: number) {
    selectedTask.value = task;
    selectedRowIndex.value = rowIndex;
    showRunNowDialog();
}
async function showRunNowDialog() {
    await loadConfirmationDialog(runNowDialog);
    showRunNowPrompt.value = true;
}


const updateShowRunNowPrompt = (newVal) => {
    showRunNowPrompt.value = newVal;
    if (!newVal) {
        running.value = false;
    }
}

const runNowNo: ConfirmationCallback = async () => {
    updateShowRunNowPrompt(false);
}


const runNowYes: ConfirmationCallback = async () => {
    if (selectedTask.value == null || selectedRowIndex.value == null) {
        updateShowRunNowPrompt(false);
        return;
    }

    running.value = true;
    const task = selectedTask.value;
    const rowIndex = selectedRowIndex.value;
    manualRunTaskName.value = task.name;

    pushNotification(
        new Notification('Task Started', `Task ${task.name} has started running.`, 'info', 6000)
    );

    const row = taskTableRow.value[rowIndex];
    row?.markManualRun(60_000);

    await updateStatusAndTime(task, rowIndex);

    updateShowRunNowPrompt(false);
    stoppedByUser.delete(task.name);

    try {
        const finalStatus = await myScheduler.runTaskNow(task);
        if (stoppedByUser.has(task.name)) {
            return;
        }

        // Prefer the actual exit code if we can fetch it
        let exitCode: number | null = null;
        let logOutput = '';
        try {
            const latest = await myTaskLog.getLatestEntryFor(task);
            if (latest && typeof latest.exitCode === 'number') {
                exitCode = latest.exitCode;
            }
            if (latest && typeof (latest as any).output === 'string') {
                logOutput = (latest as any).output;
            }
        } catch {
            // fall back to status string below
        }

        if (exitCode === 0) {
            pushNotification(
                new Notification(
                    'Task Successful',
                    `Task ${task.name} has successfully completed.`,
                    'success',
                    6000
                )
            );
        } else if (exitCode !== null) {
            pushNotification(
                new Notification(
                    'Task Failed',
                    failureNotificationText(task.name, logOutput, exitCode),
                    'error',
                    10000
                )
            );
        } else {
            const lower = (finalStatus || '').toLowerCase();
            if (lower.includes('failed')) {
                // Explicit failure
                pushNotification(
                    new Notification(
                        'Task Failed',
                        failureNotificationText(task.name, logOutput, null),
                        'error',
                        10000
                    )
                );
            } else if (
                lower.includes('inactive') ||
                lower.includes('disabled') ||
                lower.includes('stopped')
            ) {
                // Treat as stopped/cancelled
                pushNotification(
                    new Notification(
                        'Task Stopped',
                        `Task ${task.name} was stopped before completion.`,
                        'error',
                        6000
                    )
                );
            } else {
                // Only here do we report success
                pushNotification(
                    new Notification(
                        'Task Successful',
                        `Task ${task.name} has successfully completed.`,
                        'success',
                        6000
                    )
                );
            }
        }
    } catch (error) {
        pushNotification(
            new Notification(
                'Task Failed',
                `Task ${task.name} failed to complete.`,
                'error',
                6000
            )
        );
    } finally {
        // Refresh so notifiedFailures gets seeded while the guard is still active,
        // preventing the next regular poll from firing a duplicate toast.
        stoppedByUser.delete(task.name);
        if (expandedTaskName.value === task.name) {
            await row?.updateTaskStatus();
        }
        await globalLive.refreshAll();
        running.value = false;
        manualRunTaskName.value = null;
    }
};


/* Dry Run Task */
async function dryRunTaskBtn(task, rowIndex: number) {
    pushNotification(
        new Notification('Dry Run Started', `Dry run for ${task.name} started. Check logs for results.`, 'info', 6000)
    );
    const row = taskTableRow.value[rowIndex];
    row?.markManualRun(60_000, 'dryRun');
    try {
        await myScheduler.dryRunTask(task);
        pushNotification(
            new Notification('Dry Run Complete', `Dry run for ${task.name} finished. View logs for details.`, 'success', 6000)
        );
    } catch {
        pushNotification(
            new Notification('Dry Run Failed', `Dry run for ${task.name} encountered an error.`, 'error', 6000)
        );
    } finally {
        row?.clearManualAction(60_000);
        await updateStatusAndTime(task, rowIndex);
    }
}

/* Resume Task */
async function resumeTaskBtn(task, rowIndex: number) {
    pushNotification(
        new Notification('Resume Started', `Attempting to resume ${task.name}…`, 'info', 6000)
    );
    const row = taskTableRow.value[rowIndex];
    row?.markManualRun(60_000, 'resume');
    try {
        const finalStatus = await myScheduler.resumeTask(task);
        const latestEntry = await myTaskLog.getLatestEntryFor(task);
        const latestOutput = (latestEntry && typeof latestEntry === 'object')
            ? String((latestEntry as any).output || '')
            : '';
        const noResumeToken = /no resume token found|nothing to resume/i.test(latestOutput);

        if (noResumeToken) {
            pushNotification(
                new Notification(
                    'Resume Failed No resume token found',
                    `Resume for ${task.name} failed: no resume token was found. Likely causes: previous transfer completed, transfer never started, or interruption happened before receive began.`,
                    'error',
                    9000,
                )
            );
        } else if (String(finalStatus || '').toLowerCase().includes('fail')) {
            pushNotification(
                new Notification('Resume Failed', `Resume for ${task.name} encountered an error.`, 'error', 6000)
            );
        } else {
            pushNotification(
                new Notification('Resume Complete', `Resume for ${task.name} finished. View logs for details.`, 'success', 6000)
            );
        }
    } catch {
        pushNotification(
            new Notification('Resume Failed', `Resume for ${task.name} encountered an error.`, 'error', 6000)
        );
    } finally {
        row?.clearManualAction(60_000);
        await updateStatusAndTime(task, rowIndex);
    }
}


/* Stop Task Now */
const showStopNowPrompt = ref(false);
const stopNowDialog = ref();
const stopping = ref(false);

function stopTaskBtn(task, rowIndex: number) {
    selectedTask.value = task;
    selectedRowIndex.value = rowIndex;
    showStopNowDialog();
}
async function showStopNowDialog() {
    await loadConfirmationDialog(stopNowDialog);
    showStopNowPrompt.value = true;
}


const updateShowStopNowPrompt = (newVal) => {
    showStopNowPrompt.value = newVal;
    if (!newVal) {
        stopping.value = false;
    }
}

const stopNowNo: ConfirmationCallback = async () => {
    updateShowStopNowPrompt(false);
}

const stopNowYes: ConfirmationCallback = async () => {
    if (selectedTask.value == null || selectedRowIndex.value == null) {
        updateShowStopNowPrompt(false);
        return;
    }

    stopping.value = true;
    const task = selectedTask.value;
    const rowIndex = selectedRowIndex.value;

    pushNotification(
        new Notification('Task Stopping', `Task ${task.name} is stopping.`, 'info', 6000)
    );

    const row = taskTableRow.value[rowIndex];

    // End the manual window immediately so the row flips back to "Run Now"
    row?.markManualRun(0);   // manualRunUntil = now → manualWindowActive becomes false

    await updateStatusAndTime(task, rowIndex);

    updateShowStopNowPrompt(false);

    stoppedByUser.add(task.name);
    try {
        await myScheduler.stopTaskNow(task);
        pushNotification(
            new Notification(
                'Task Stopped',
                `Task ${task.name} has successfully been stopped.`,
                'success',
                6000
            )
        );
    } catch (error) {
        stoppedByUser.delete(task.name);
        pushNotification(
            new Notification(
                'Task Stop Failed',
                `Task ${task.name} failed to stop.`,
                'error',
                6000
            )
        );
    } finally {
        stopping.value = false;
    }
};



/* Remove Task */
const showRemoveTaskPrompt = ref(false);
const removeTaskDialog = ref();
const removing = ref(false);

function removeTaskBtn(task) {
    console.log('removeTaskBtn triggered');
    selectedTask.value = task;

    showRemoveTaskDialog();
}
async function showRemoveTaskDialog() {
    await loadConfirmationDialog(removeTaskDialog);
    showRemoveTaskPrompt.value = true;
}
const removeTaskYes: ConfirmationCallback = async () => {
    removing.value = true;
    await myScheduler.unregisterTaskInstance(selectedTask.value!);
    removing.value = false;
    updateShowRemoveTaskPrompt(false);
    loading.value = true;
    await myScheduler.loadTaskInstances();
    loading.value = false;
}
const removeTaskNo: ConfirmationCallback = async () => {
    updateShowRemoveTaskPrompt(false);
}
const updateShowRemoveTaskPrompt = (newVal) => {
    showRemoveTaskPrompt.value = newVal;
    if (!newVal) {
        removing.value = false;
    }
}


/* Batch Delete Tasks */
const deleteMode = ref(false);
const selectedForDelete = ref<Set<string>>(new Set());
const batchDeleting = ref(false);
const batchDeleteProgress = ref(0);
const showBatchDeletePrompt = ref(false);
const batchDeleteDialog = ref();

function enterDeleteMode() {
    deleteMode.value = true;
    selectedForDelete.value = new Set();
}

function exitDeleteMode() {
    deleteMode.value = false;
    selectedForDelete.value = new Set();
}

function toggleTaskSelection(taskName: string, selected: boolean) {
    const next = new Set(selectedForDelete.value);
    if (selected) {
        next.add(taskName);
    } else {
        next.delete(taskName);
    }
    selectedForDelete.value = next;
}

const allSelected = computed(() => {
    if (filteredAndSortedTasks.value.length === 0) return false;
    return filteredAndSortedTasks.value.every(t => selectedForDelete.value.has(t.name));
});

function toggleSelectAll() {
    if (allSelected.value) {
        selectedForDelete.value = new Set();
    } else {
        selectedForDelete.value = new Set(filteredAndSortedTasks.value.map(t => t.name));
    }
}

async function confirmBatchDelete() {
    await loadConfirmationDialog(batchDeleteDialog);
    showBatchDeletePrompt.value = true;
}

const updateShowBatchDeletePrompt = (newVal) => {
    showBatchDeletePrompt.value = newVal;
    if (!newVal) {
        batchDeleting.value = false;
    }
}

const batchDeleteNo: ConfirmationCallback = async () => {
    updateShowBatchDeletePrompt(false);
}

const batchDeleteYes: ConfirmationCallback = async () => {
    batchDeleting.value = true;
    batchDeleteProgress.value = 0;
    const tasksToDelete = taskInstances.value.filter(t => selectedForDelete.value.has(t.name));
    const errors: string[] = [];

    for (const task of tasksToDelete) {
        try {
            await myScheduler.unregisterTaskInstance(task);
            batchDeleteProgress.value++;
        } catch (e: any) {
            errors.push(`${task.name}: ${e?.message ?? String(e)}`);
            batchDeleteProgress.value++;
        }
    }

    updateShowBatchDeletePrompt(false);

    if (errors.length > 0) {
        pushNotification(
            new Notification(
                'Batch Delete Completed with Errors',
                `Deleted ${tasksToDelete.length - errors.length} task(s). Errors: ${errors.join('; ')}`,
                'warning',
                10000
            )
        );
    } else {
        pushNotification(
            new Notification(
                'Tasks Deleted',
                `Successfully deleted ${tasksToDelete.length} task${tasksToDelete.length > 1 ? 's' : ''}.`,
                'success',
                6000
            )
        );
    }

    exitDeleteMode();
    loading.value = true;
    await myScheduler.loadTaskInstances();
    loading.value = false;
}


/* Schedule Management */
const scheduleMode = ref('');
const showThisScheduleWizard = ref(false);
function manageScheduleBtn(task) {
    selectedTask.value = task;
    if (selectedTask.value!.schedule && selectedTask.value!.schedule.intervals.length >= 1) {
        scheduleMode.value = 'edit';
    } else {
        scheduleMode.value = 'new';
    }
    showThisScheduleWizardComponent();
}
const scheduleWizardComponent = ref();
const loadScheduleWizardComponent = async () => {
    console.log('loadScheduleWizard triggered');
    const module = await import('../components/modals/ManageSchedule.vue');
    scheduleWizardComponent.value = module.default;
}

async function showThisScheduleWizardComponent() {
    try {
        await loadScheduleWizardComponent();
        showThisScheduleWizard.value = true;
    } catch (error) {
        console.error('Failed to load Schedule Wizard Component:', error);
    }
}
const updateShowThisScheduleWizardComponent = (newVal) => {
    showThisScheduleWizard.value = newVal;
}

const addScheduleHandler = async (task) => {
    selectedTask.value = task;
    scheduleMode.value = 'new';
    await loadScheduleWizardComponent();
    showThisScheduleWizard.value = true;
}


/* Task Log View */
const showLogView = ref(false);
async function viewLogsBtn(task) {
    selectedTask.value = task;
    await loadLogViewComponent();
    showLogView.value = true;
}


const logViewComponent = ref();
async function loadLogViewComponent() {
    const module = await import('../components/modals/LogView.vue');
    logViewComponent.value = module.default;
}


const updateShowLogViewComponent = (newVal) => {
    showLogView.value = newVal;
}


/* Scheduler Settings */
const showSettings = ref(false);
const settingsComponent = ref();

async function settingsBtn() {
    const module = await import('../components/modals/SchedulerSettings.vue');
    settingsComponent.value = module.default;
    showSettings.value = true;
}


/* Searching + Sorting List */
const searchItem = ref('');
const filterItem = ref('no_filter');
const sortMode = ref<string | null>(null);
const sort = ref<{ field: keyof TaskInstanceType | null; order: number }>({
    field: null,
    order: 1,
});

const filteredAndSortedTasks = computed(() => {
    let filteredTasks = taskInstances.value;

    if (searchItem.value) {
        const searchQuery = searchItem.value.toLowerCase();
        filteredTasks = filteredTasks.filter(task => {
            for (const key in task) {
                const value = task[key];
                if (value && value.toString().toLowerCase().includes(searchQuery)) {
                    return true;
                }
            }
            return false;
        });
    }

    return sortTasks(filteredTasks);
});


const sortTasks = (tasksToSort: TaskInstanceType[]) => {
    if (!sort.value.field) return tasksToSort;

    const field = sort.value.field as keyof TaskInstanceType;

    return [...tasksToSort].sort((a, b) => {
        const factor = sort.value.order === 1 ? 1 : -1;
        const valueA = a[field] as string | number | null;
        const valueB = b[field] as string | number | null;

        if (valueA === null || valueB === null) {
            return valueA === null ? 1 : -1;
        }

        if (typeof valueA === 'string' && typeof valueB === 'string') {
            return factor * valueA.localeCompare(valueB);
        }

        return factor * ((valueA as number) - (valueB as number));
    });
};


const sortBy = (field: keyof TaskInstanceType) => {
    if (sort.value.field === field) {
        sort.value.order = -sort.value.order;
    } else {
        sort.value.field = field;
        sort.value.order = 1;
    }
    sortIconFlip();
};


function sortIconFlip() {
    if (sort.value.order == 1) {
        sortMode.value = 'asc';
    } else if (sort.value.order == -1) {
        sortMode.value = 'desc';
    } else {
        sortMode.value = null;
    }
}

provide('show-task-wizard', showTaskWizard);
provide('show-schedule-wizard', showThisScheduleWizard);
provide('show-edit-task-wizard', showEditTaskWizard);
provide('show-log-view', showLogView);
provide('show-notes-view', showNotesPrompt);

</script>
