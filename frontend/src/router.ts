import { createRouter, createWebHistory } from 'vue-router'

// Views are lazy-loaded so the Cockpit (first paint) stays small.
export const routes = [
  { path: '/', name: 'Cockpit', component: () => import('./views/Cockpit.vue') },
  { path: '/live', name: 'Live', component: () => import('./views/Live.vue') },
  { path: '/analysis', name: 'Analysis', component: () => import('./views/Analysis.vue') },
  { path: '/fans', name: 'Fans', component: () => import('./views/Fans.vue') },
  { path: '/learn', name: 'Learn', component: () => import('./views/Learn.vue') },
  { path: '/compare', name: 'Compare', component: () => import('./views/Compare.vue') },
  { path: '/manual', name: 'Manual', component: () => import('./views/Manual.vue') },
  { path: '/events', name: 'Events', component: () => import('./views/Events.vue') },
  { path: '/settings', name: 'Settings', component: () => import('./views/Settings.vue') },
]

export const router = createRouter({
  history: createWebHistory(),
  routes: [...routes, { path: '/:pathMatch(.*)*', redirect: '/' }],
})
