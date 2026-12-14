<template>
    <div class="task-parameters mt-3">
        <ZfsRepTaskParams v-if="template!.name == 'ZFS Replication Task'" ref="activeComponent" :simple="props.simple"
            :parameterSchema="template!.parameterSchema" :task="props.task" @open-wireshield="emit('open-wireshield')" />
        <AutomatedSnapshotTaskParams v-else-if="template!.name == 'Automated Snapshot Task'" ref="activeComponent"
            :simple="props.simple" :parameterSchema="template!.parameterSchema" :task="props.task" />
        <RsyncTaskParams v-else-if="template!.name == 'Rsync Task'" ref="activeComponent" :simple="props.simple"
            :parameterSchema="template!.parameterSchema" :task="props.task" @open-wireshield="emit('open-wireshield')" />
        <ScrubTaskParams v-else-if="template!.name == 'Scrub Task'" ref="activeComponent"
            :parameterSchema="template!.parameterSchema" :task="props.task" />
        <SmartTestTaskParams v-else-if="template!.name == 'SMART Test'" ref="activeComponent"
            :parameterSchema="template!.parameterSchema" :task="props.task" />
        <CloudSyncParams v-else-if="template!.name == 'Cloud Sync Task'" ref="activeComponent" :simple="props.simple"
            :parameterSchema="template!.parameterSchema" :task="props.task" />
        <CustomTaskParams v-else-if="template!.name == 'Custom Task'" ref="activeComponent"
            :parameterSchema="template!.parameterSchema" :task="props.task" />
    </div>
</template>
<script setup lang="ts">

import { ref, computed } from 'vue';
import ZfsRepTaskParams from './task-parameters/ZfsRepTaskParams.vue'
import AutomatedSnapshotTaskParams from './task-parameters/AutomatedSnapshotTaskParams.vue'
import RsyncTaskParams from './task-parameters/RsyncTaskParams.vue';
import ScrubTaskParams from './task-parameters/ScrubTaskParams.vue';
import SmartTestTaskParams from './task-parameters/SmartTestTaskParams.vue';
import CloudSyncParams from './task-parameters/CloudSyncParams.vue';
import CustomTaskParams from './task-parameters/CustomTaskParams.vue';

interface ParameterInputProps {
    selectedTemplate: TaskTemplateType;
    task?: TaskInstanceType;
    simple?: boolean;
}

const props = defineProps<ParameterInputProps>();
const emit = defineEmits<{ 'open-wireshield': [] }>();

// Define allowed template names for simple mode
const simpleAllowed = [
    'ZFS Replication Task',
    'Automated Snapshot Task',
    'Scrub Task',
    'Rsync Task',
    'Cloud Sync Task'
];

// const template = computed(() => props.selectedTemplate);
const template = computed(() => {
    if (props.simple && !simpleAllowed.includes(props.selectedTemplate.name)) {
        return null; // Block disallowed components
    }
    return props.selectedTemplate;
});

const activeComponent = ref<InstanceType<typeof ZfsRepTaskParams | typeof AutomatedSnapshotTaskParams | typeof RsyncTaskParams | typeof ScrubTaskParams | typeof SmartTestTaskParams | typeof CloudSyncParams | typeof CustomTaskParams  > | null>(null);

async function validation() {
    await activeComponent.value?.validateParams();
}

function clearTaskParamErrorTags() {
    activeComponent.value?.clearErrorTags();
}

function hasChanges() {
    const child = activeComponent.value as any;
    if (!child || child.initializing) return false;
    return child.hasChanges?.() === true;
}

/** Pushes the child's current form state into the shared `parameters` ref. Returns false while the child is still loading an existing task. */
function syncParams(): boolean {
    const child = activeComponent.value as any;
    if (!child || child.initializing) return false;
    try { child.setParams?.(); } catch { /* form not complete enough yet */ }
    return true;
}

defineExpose({
    validation,
    clearTaskParamErrorTags,
    hasChanges,
    syncParams
});
</script>