<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import SyncTag from './SyncTag.vue'
import { themeName } from '../common/helper'
import { useAutopeer } from '../store'

const route = useRoute()
const store = useAutopeer()
const transitionName = ref('page-transition')

watch(
  () => route.path,
  () => {
    transitionName.value = 'page-transition'
  },
)

const { t } = useI18n()
const retrying = computed(() => store.syncStates.value.filter(item => item.status === 'retrying'))
const otherFailedNodes = computed(() =>
  store.failedNodes.value.filter(id => id !== route.params.node))
const requests = computed(() => store.jobs.value.map(job => {
  const status = job.status === 'saved' && job.result.mode === 'deploy' ? 'pending' : job.status
  return { ...job, status } as const
}))
const active = computed(() => requests.value.filter(job =>
  ['queued', 'running', 'validating', 'committing', 'pending', 'applying'].includes(job.status)))
const expanded = ref(false)
const visible = computed(() => expanded.value ? requests.value : active.value)
const latest = computed(() => requests.value[0])
watch(() => store.currentUser.value, () => { expanded.value = false })
</script>

<template>
  <a-layout-content id="content">
    <a-layout class="page" :class="themeName">
      <div class="flash">
        <a-alert
          v-if="store.error.value"
          type="error"
          :message="store.error.value"
          closable
          show-icon
          @close="store.clearError()"
        />
        <a-alert
          v-if="store.notice.value"
          type="success"
          :message="store.notice.value"
          closable
          show-icon
          @close="store.clearNotice()"
        />
        <a-alert v-if="store.pollFailed.value" type="warning" show-icon :message="t('sync.offline')" />
        <a-alert v-if="otherFailedNodes.length" type="warning" show-icon
          :message="t('sync.refreshFailed', { nodes: otherFailedNodes.join(', ') })" />
        <a-alert v-for="state in retrying" :key="`${state.node}:${state.asn}`" type="warning" show-icon>
          <template #message>
            {{ state.node }} · AS{{ state.asn }} · {{ t('sync.' + state.desired_state) }} ·
            <template v-if="store.retryPending(state)">{{ t('sync.queued') }}</template>
            <template v-else>
              {{ t('sync.retrying') }}
              {{ state.next_retry_at ? new Date(state.next_retry_at * 1000).toLocaleTimeString() : '' }}
              <a-button type="link" size="small" @click="store.retrySync(state)">{{ t('sync.retry') }}</a-button>
            </template>
          </template>
        </a-alert>
        <section v-if="store.jobs.value.length" class="jobs">
          <div class="job-heading">
            <a-button v-if="requests.length > active.length" type="text" size="small"
              @click="expanded = !expanded" :aria-expanded="expanded">
              {{ expanded ? '▾' : '▸' }} {{ t('sync.jobs') }} ({{ requests.length }})
            </a-button>
            <span v-if="active.length">{{ t('sync.active', { count: active.length }) }}</span>
            <template v-else-if="!expanded && latest">
              <span>{{ latest.node }} · AS{{ latest.peer_asn }} · {{ t('sync.' + latest.kind) }}</span>
              <SyncTag :status="latest.status" />
              <span v-if="latest.status === 'failed'" role="alert">{{ latest.error }}</span>
            </template>
          </div>
          <div v-for="job in visible" :key="job.id" class="job">
            <span>{{ job.node }} · AS{{ job.peer_asn }}</span>
            <span>{{ t('sync.' + job.kind) }}</span>
            <code v-if="job.result.commit_sha" class="mono">{{ String(job.result.commit_sha).slice(0, 8) }}</code>
            <SyncTag :status="job.status" />
            <span v-if="job.error">{{ job.error }}</span>
          </div>
        </section>
      </div>

      <router-view v-slot="{ Component, route: r }">
        <transition :name="transitionName" mode="out-in" appear>
          <component :is="Component" :key="r.path" />
        </transition>
      </router-view>
    </a-layout>
  </a-layout-content>
</template>

<style scoped>
#content {
  width: 100%;
}

#content:deep(.page) {
  padding-top: 65px;
  overflow: hidden;
  max-width: 1440px;
  margin: 0 auto;
  min-height: 100vh;
}

#content:deep(.page).light {
  background-color: #fff;
}

#content:deep(.page).dark {
  background-color: #161616;
  color: #949fa9;
}

.flash {
  position: relative;
  z-index: 5;
  width: 100%;
  max-width: 1200px;
  grid-template-columns: minmax(0, 1fr);
  overflow-wrap: anywhere;
  margin: 16px auto 0;
  padding: 0 24px;
  display: grid;
  gap: 8px;
}

.flash:empty {
  display: none;
}

.job-heading,
.job {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 8px;
  border-bottom: 1px solid #80808026;
  font-size: 13px;
}

.mono {
  font-family: 'JetBrains Mono', 'SF Mono', Monaco, Consolas, monospace;
  font-size: 0.9em;
}

.page-transition-enter-active,
.page-transition-leave-active {
  transition: all 0.32s cubic-bezier(0.25, 0.46, 0.45, 0.94);
}

.page-transition-enter-from {
  opacity: 0;
  transform: translateY(24px) scale(0.98);
}

.page-transition-leave-to {
  opacity: 0;
  transform: translateY(-12px) scale(1.01);
}
</style>
