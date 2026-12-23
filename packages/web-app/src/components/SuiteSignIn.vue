<script setup lang="ts">
/**
 * The login page's content in suite mode (`auth-mode.ts`): the suite's sign-in service signs people in, so
 * this is one button that takes the browser there (a full page load, through identity-svc's session service),
 * and the place a sign-in that did not finish comes back to (`?error=<code>`).
 * It never starts the round trip by itself: after "Log out", or after `no_access`, that would sign the person
 * straight back in or go round in a loop.
 */
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { signInError, signInUrl } from '../auth-mode'
import { useAppName } from '../bootstrap'

const route = useRoute()
const app = useAppName()
const error = computed(() => signInError(route.query.error))
const href = computed(() => signInUrl(app, route.query.returnTo))
</script>

<template>
  <div class="stack">
    <v-alert v-if="error" type="error" variant="tonal" density="compact">{{ error }}</v-alert>
    <p class="t-body">You sign in on the CIMH sign-in page, with one account for every CIMH application. New here? Create your account there too.</p>
    <v-btn :href="href" color="primary" size="large" class="m3" block>Sign in</v-btn>
  </div>
</template>
