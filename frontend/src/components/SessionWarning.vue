<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { useAutopeer } from '@/store'

defineProps<{ node: string }>()
const { t } = useI18n()
const store = useAutopeer()
</script>

<template>
  <a-alert type="warning" show-icon :message="t('sync.refreshFailed', { nodes: node })">
    <template #action>
      <a-button size="small" :loading="store.refreshing.value" @click="store.refreshSessions(node)">
        {{ t('common.refresh') }}
      </a-button>
    </template>
  </a-alert>
</template>
