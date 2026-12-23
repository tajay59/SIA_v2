<script setup lang="ts">
/** A-21 log in (as S-16). Customers get the "staff only" screen; admins without MFA go to setup first. */
import { AuthCard, AuthNotice, LoginForm, safeReturnTo, suiteMode, SuiteSignIn } from '@cimh/web-app'
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'

definePage({ meta: { guard: 'public', title: 'Log in', layout: 'bare' } })

const route = useRoute()
const router = useRouter()
// Suite mode: the sign-in service's pages; this page is the way there and where a failed sign-in returns.
const suite = suiteMode()
const NOTICES: Record<string, string> = {
  'password-changed': 'Password changed. Log in with your new password.',
  'mfa-enabled': 'Two-step verification is on. Log in again with a code from your app.',
  'account-active': 'Your email is verified. Log in to continue.',
}
const notice = computed(() => NOTICES[String(route.query.notice ?? '')])

function done() {
  void router.replace(safeReturnTo(route.query.returnTo, '/'))
}
</script>

<template>
  <AuthCard v-if="suite" title="Sign in" subtitle="Stores, inventory and requests for CIMH staff.">
    <SuiteSignIn />
    <template #footer>
      <span>Trouble signing in? Ask a SIA administrator.</span>
    </template>
  </AuthCard>
  <AuthCard v-else title="Welcome back" subtitle="Stores, inventory and requests for CIMH staff.">
    <AuthNotice v-if="notice" :text="notice" />
    <LoginForm
      verify-path="/verify"
      forgot-path="/forgot-password"
      :skip-initial-focus="!!notice"
      :initial-email="typeof route.query.email === 'string' ? route.query.email : ''"
      @success="done"
    />
    <template #footer>
      <span>New at CIMH? <router-link to="/signup">Create a staff account</router-link></span>
      <span>Trouble logging in? Ask a SIA administrator.</span>
    </template>
  </AuthCard>
</template>
