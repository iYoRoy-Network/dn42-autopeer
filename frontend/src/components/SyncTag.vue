<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { JobStatus, SyncState } from '@/common/packetHandler'

const { t } = useI18n()
defineProps<{ status: JobStatus | SyncState['status'] | 'unknown' }>()
const colors = {
  queued: 'blue', running: 'processing', validating: 'processing', committing: 'processing',
  pending: 'blue', applying: 'processing', saved: 'purple', retrying: 'orange',
  synced: 'green', succeeded: 'green', failed: 'red', superseded: 'default', unknown: 'default',
}
</script>

<template>
  <a-tag :color="colors[status]">{{ t('sync.' + status) }}</a-tag>
</template>
