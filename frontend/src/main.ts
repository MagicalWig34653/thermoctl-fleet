import { mount } from 'svelte';
import Apartments, { type ApartmentsView } from './Apartments.svelte';
import Appearance from './Appearance.svelte';
import Metrics, { type PortfolioMetrics } from './Metrics.svelte';
import Navigation, { type NavLink } from './Navigation.svelte';
import './app.css';

type Shell = {
  links: NavLink[];
  metrics: PortfolioMetrics;
};

async function enhance() {
  const appearance = document.getElementById('fleet-appearance');
  if (appearance) mount(Appearance, { target: appearance });

  const nav = document.getElementById('nav');
  if (!nav) return;

  try {
    const response = await fetch('/ui/api/v1/shell', { redirect: 'error' });
    if (!response.ok) return;
    const shell: Shell = await response.json();

    // Keep the functional server-rendered controls until the replacement exists.
    // Avoid stealing focus when the request completed after the user began navigating.
    if (!nav.contains(document.activeElement)) {
      const navigation = document.createElement('div');
      mount(Navigation, {
        target: navigation,
        props: { links: shell.links, active: nav.dataset.activeArea ?? '' },
      });
      nav.replaceChildren(navigation);
    }

    const metrics = document.getElementById('fleet-metrics');
    if (metrics) {
      const cards = document.createElement('div');
      mount(Metrics, { target: cards, props: { metrics: shell.metrics } });
      metrics.replaceChildren(cards);
      metrics.classList.remove('metrics');
    }
  } catch {
    // Network errors and older servers leave the current page navigable.
  }
}

void enhance();

async function enhanceApartments(target: HTMLElement) {
  try {
    const response = await fetch('/ui/api/v1/apartments' + location.search, { redirect: 'error' });
    if (!response.ok) return;
    const view: ApartmentsView = await response.json();

    if (!target.contains(document.activeElement)) {
      const content = document.createElement('div');
      mount(Apartments, { target: content, props: { view } });
      target.replaceChildren(content);
    }
  } catch {
    // The existing filter form continues to work.
  }
}

const apartments = document.getElementById('fleet-apartments');
if (apartments) void enhanceApartments(apartments);
