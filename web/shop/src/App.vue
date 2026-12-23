<script setup lang="ts">
/**
 * SHOP shell, same structure as the legacy SHOP (App.vue, TopAppBar, BottomNavBar, Footer):
 * desktop = top bar (brand left, main navigation centred, account + theme right); phones = no top bar,
 * bottom navigation (Menu, Catalogue, Pro Bono, Requests); footer on every page but the sign-in pages.
 * The sign-in pages (login, sign-up, verify, password) show only their card: no top bar, bottom bar or
 * footer; the logo links home. Customers and visitors get the cart (with a count; visitors log in first)
 * in both bars, as in legacy. Admin announcements sit above everything (AnnouncementBar).
 */
import { AnnouncementBar, AppNotifier, shopDir, signInUrl, suiteMode, useCart, useSession, useThemeMode } from '@cimh/web-app'
import logo from '@cimh/web-app/assets/brand/stores-wordmark.svg'
import logoWhite from '@cimh/web-app/assets/brand/stores-wordmark-dark.svg'
import {
  mdiAccountCircleOutline,
  mdiCartOutline,
  mdiClipboardTextOutline,
  mdiGiftOutline,
  mdiHomeOutline,
  mdiLogin,
  mdiLogout,
  mdiMenu,
  mdiViewGridOutline,
  mdiWeatherNight,
  mdiWhiteBalanceSunny,
} from '@mdi/js'
import { computed, ref, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { useRoute, useRouter } from 'vue-router'
import OutstandingPaymentsDialog from './components/OutstandingPaymentsDialog.vue'
import ShopFooter from './components/ShopFooter.vue'

const session = useSession()
const route = useRoute()
const router = useRouter()
const { mdAndUp } = useDisplay()
const { dark, toggle } = useThemeMode()
const brand = computed(() => (dark.value ? logoWhite : logo))
const SIGN_IN_PAGES = ['/login', '/signup', '/verify', '/pending-approval', '/forgot-password', '/reset-password']
const signInPage = computed(() => SIGN_IN_PAGES.includes(route.path))
// Cart and request pages are tasks: a slim footer, not the four-column directory (critique 2026-11-15).
const flowPage = computed(() => route.path === '/cart' || route.path.startsWith('/requests'))
const loginQuery = computed(() => (route.path === '/' || signInPage.value ? {} : { returnTo: route.fullPath }))
// Suite mode: "Sign in" and "Sign up" leave for the sign-in service (a full page load) and come back here.
const suite = suiteMode()
const signIn = computed(() => signInUrl('shop', route.path === '/' || signInPage.value ? undefined : route.fullPath))
const menu = ref(false)
const cart = useCart()
watch(
  () => session.isCustomer,
  (yes) => (yes ? void cart.load().catch(() => undefined) : cart.reset()),
  { immediate: true },
)

// Cart for customers and for visitors (it asks them to log in first, then opens); CIMH accounts cannot request.
const showCart = computed(() => session.isCustomer || !session.isLoggedIn)
const cartTo = computed(() => (session.isLoggedIn ? '/cart' : { path: '/login', query: { returnTo: '/cart' } }))

const nav = computed(() => [
  { to: '/catalogue', title: 'Catalogue', icon: mdiViewGridOutline, show: true },
  { to: '/pro-bono', title: 'Pro Bono', icon: mdiGiftOutline, show: true },
  { to: '/requests', title: 'Orders', short: 'Orders', icon: mdiClipboardTextOutline, show: session.isCustomer },
])

async function logout() {
  menu.value = false
  await session.logout()
  await router.push('/')
}
</script>

<template>
  <v-app>
    <a href="#main" class="skip-link">Skip to content</a>
    <!-- Announcements (plan 2026-11-23): every page, sign-in pages and signed-out visitors included. -->
    <AnnouncementBar app="shop" />
    <v-app-bar v-if="mdAndUp && !signInPage" flat border="b" height="72" color="surface">
      <div class="bar">
        <router-link to="/" class="brand" aria-label="CIMH Stores home">
          <img :src="brand" alt="CIMH Stores" height="30" width="206" />
        </router-link>
        <nav class="nav" aria-label="Main">
          <router-link v-for="n in nav.filter((x) => x.show)" :key="n.to" :to="n.to" class="nav-link">{{ n.title }}</router-link>
        </nav>
        <div class="right">
          <v-btn v-if="showCart" :to="cartTo" variant="text" icon data-cart-target :aria-label="`Cart, ${cart.count} items`">
            <v-badge :model-value="cart.count > 0" :content="cart.count" color="primary">
              <v-icon :icon="mdiCartOutline" />
            </v-badge>
          </v-btn>
          <v-btn
            variant="text"
            :icon="dark ? mdiWhiteBalanceSunny : mdiWeatherNight"
            :aria-label="dark ? 'Use light theme' : 'Use dark theme'"
            @click="toggle"
          />
          <v-menu v-if="session.isLoggedIn" location="bottom end">
            <template #activator="{ props }">
              <v-btn v-bind="props" variant="text" :prepend-icon="mdiAccountCircleOutline">{{ session.account?.firstname }}</v-btn>
            </template>
            <v-list density="compact" min-width="200">
              <v-list-item to="/account" title="Profile" :prepend-icon="mdiAccountCircleOutline" />
              <v-list-item :prepend-icon="mdiLogout" title="Log out" @click="logout" />
            </v-list>
          </v-menu>
          <template v-else-if="suite">
            <v-btn :href="signIn" variant="text">Sign in</v-btn>
            <v-btn :href="signIn" color="primary" variant="flat">Sign up</v-btn>
          </template>
          <template v-else>
            <v-btn :to="{ path: '/login', query: loginQuery }" variant="text">Log in</v-btn>
            <v-btn to="/signup" color="primary" variant="flat">Sign up</v-btn>
          </template>
        </div>
      </div>
    </v-app-bar>

    <v-main id="main">
      <AppNotifier />
      <OutstandingPaymentsDialog />
      <router-view v-slot="{ Component, route: r }">
        <!-- Sign-in pages have their own transition (AuthCard); a fade here kept the old form on screen while the next page arrived. -->
        <Transition :name="r.meta.layout === 'bare' ? 'page-none' : `page-${shopDir}`" mode="out-in">
          <component :is="Component" :key="r.path" />
        </Transition>
      </router-view>
      <ShopFooter v-if="!signInPage" :slim="flowPage" />
    </v-main>

    <v-bottom-navigation v-if="!mdAndUp && !signInPage" grow height="64" border="t" color="primary" aria-label="Main">
      <v-menu v-model="menu" location="top start" :close-on-content-click="false">
        <template #activator="{ props }">
          <v-btn v-bind="props" :prepend-icon="mdiMenu" stacked>Menu</v-btn>
        </template>
        <v-card min-width="240">
          <v-list density="comfortable">
            <v-list-item v-if="session.isLoggedIn" :title="session.displayName" :subtitle="session.account?.email" />
            <v-list-item to="/" title="Home" :prepend-icon="mdiHomeOutline" @click="menu = false" />
            <v-list-item v-if="session.isLoggedIn" to="/account" title="Profile" :prepend-icon="mdiAccountCircleOutline" @click="menu = false" />
            <v-list-item :title="dark ? 'Light theme' : 'Dark theme'" :prepend-icon="dark ? mdiWhiteBalanceSunny : mdiWeatherNight" @click="toggle" />
            <v-list-item v-if="session.isLoggedIn" title="Log out" :prepend-icon="mdiLogout" @click="logout" />
            <template v-else-if="suite">
              <v-list-item :href="signIn" title="Sign in" :prepend-icon="mdiLogin" />
              <v-list-item :href="signIn" title="Sign up" :prepend-icon="mdiAccountCircleOutline" />
            </template>
            <template v-else>
              <v-list-item :to="{ path: '/login', query: loginQuery }" title="Log in" :prepend-icon="mdiLogin" @click="menu = false" />
              <v-list-item to="/signup" title="Sign up" :prepend-icon="mdiAccountCircleOutline" @click="menu = false" />
            </template>
          </v-list>
        </v-card>
      </v-menu>
      <!-- Accessible names match the desktop bar (the visible short label is part of each name, WCAG 2.5.3). -->
      <v-btn v-for="n in nav.filter((x) => x.show)" :key="n.to" :to="n.to" :prepend-icon="n.icon" :aria-label="n.title" stacked>{{ n.short ?? n.title }}</v-btn>
      <v-btn v-if="showCart" :to="cartTo" data-cart-target :aria-label="`Cart, ${cart.count} items`" stacked>
        <v-badge :model-value="cart.count > 0" :content="cart.count" color="primary"><v-icon :icon="mdiCartOutline" /></v-badge>
        Cart
      </v-btn>
    </v-bottom-navigation>
  </v-app>
</template>

<style scoped>
.bar {
  width: 100%;
  max-width: 1200px;
  margin: 0 auto;
  padding: 0 var(--sp-4);
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  gap: var(--sp-4);
}
.brand {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  text-decoration: none;
  color: inherit;
  justify-self: start;
}
.brand img {
  height: 30px;
  width: auto;
}
.brand-name {
  font-size: 14px;
  font-weight: 600;
  opacity: 0.72;
}
.nav {
  display: flex;
  gap: var(--sp-6);
}
.nav-link {
  position: relative;
  padding: 8px 2px;
  font-size: 15px;
  font-weight: 500;
  color: rgb(var(--v-theme-on-surface));
  text-decoration: none;
}
.nav-link:hover {
  color: rgb(var(--v-theme-primary));
}
.nav-link.router-link-active {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}
.nav-link.router-link-active::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: -2px;
  height: 2px;
  border-radius: 2px;
  background: rgb(var(--v-theme-primary));
}
.right {
  justify-self: end;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.skip-link {
  position: absolute;
  left: -9999px;
  top: 8px;
  z-index: 2000;
  background: rgb(var(--v-theme-surface));
  padding: 8px 12px;
  border-radius: 4px;
}
.skip-link:focus {
  left: 8px;
}
</style>

<style>
/* Cart buttons: Vuetify clips a round button's overflow, which cut the count badge off (11+ items). */
.v-btn[data-cart-target] {
  overflow: visible;
}
/* ...so its hover/press layers keep the button's own shape. */
.v-btn[data-cart-target] > .v-btn__overlay,
.v-btn[data-cart-target] > .v-btn__underlay,
.v-btn[data-cart-target] .v-ripple__container {
  border-radius: inherit;
  overflow: hidden;
}

/* Page motion between SHOP pages (direction from web-app auth-motion.ts `shopDir`): the old page fades out
   fast, the new one slides in a short way and settles. Only opacity and transform; bars and footer stay. */
/* (page-quiet below: Orders list ↔ one request.) */
.page-fwd-leave-active,
.page-back-leave-active {
  transition: opacity 90ms ease-in;
}
.page-fwd-leave-to,
.page-back-leave-to {
  opacity: 0;
}
.page-fwd-enter-active,
.page-back-enter-active {
  transition: opacity 220ms ease-out, transform 280ms cubic-bezier(0.16, 1, 0.3, 1);
}
.page-fwd-enter-from {
  opacity: 0;
  transform: translate3d(16px, 0, 0);
}
.page-back-enter-from {
  opacity: 0;
  transform: translate3d(-16px, 0, 0);
}
/* Orders list ↔ one request (shopDir 'quiet'): the same papers seen two ways, so no sideways travel. A short
   cross-fade with a 4 px settle; the list's rows and the sheet's entrance stay still on this arrival. */
.page-quiet-leave-active {
  transition: opacity 70ms ease-in;
}
.page-quiet-leave-to {
  opacity: 0;
}
.page-quiet-enter-active {
  transition: opacity 180ms ease-out, transform 240ms cubic-bezier(0.16, 1, 0.3, 1);
}
.page-quiet-enter-from {
  opacity: 0;
  transform: translate3d(0, 4px, 0);
}
@media (prefers-reduced-motion: reduce) {
  .page-fwd-enter-from,
  .page-back-enter-from,
  .page-quiet-enter-from {
    transform: none;
  }
}
/* Phones: five bottom-nav items at Vuetify's 80 px minimum overflowed 360 px ("Menu" cut, "Pro Bono" on two lines). */
.v-bottom-navigation .v-btn {
  min-width: 0;
  padding: 0 2px;
}
.v-bottom-navigation .v-btn__content {
  white-space: nowrap;
  font-size: 12px;
}
</style>
