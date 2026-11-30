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

async function readView<T>(url: string): Promise<T | undefined> {
  const response = await fetch(url, { redirect: 'error' });
  if (response.ok) return response.json();
}

async function enhanceShell() {
  const appearance = document.getElementById('fleet-appearance');
  if (appearance) mount(Appearance, { target: appearance });

  const nav = document.getElementById('nav');
  if (!nav) return;
  const metrics = document.getElementById('fleet-metrics');

  try {
    const initialLinks = nav.dataset.uiView;
    const initialMetrics = metrics?.dataset.uiView;
    const shell = !initialLinks || (metrics && !initialMetrics)
      ? await readView<Shell>('/ui/api/v1/shell')
      : undefined;
    const links: NavLink[] | undefined = initialLinks ? JSON.parse(initialLinks) : shell?.links;
    if (links && !nav.contains(document.activeElement)) {
      // Keep the existing links until the replacement exists and respect keyboard focus.
      const content = document.createElement('div');
      mount(Navigation, {
        target: content,
        props: { links, active: nav.dataset.activeArea ?? '' },
      });
      nav.replaceChildren(content);
    }

    const values: PortfolioMetrics | undefined =
      initialMetrics ? JSON.parse(initialMetrics) : shell?.metrics;
    if (metrics && values) {
      const cards = document.createElement('div');
      mount(Metrics, { target: cards, props: { metrics: values } });
      metrics.replaceChildren(cards);
      metrics.classList.remove('metrics');
    }
  } catch {
    // Network errors and older servers leave the current page navigable.
  }
}

async function enhanceApartments(target: HTMLElement) {
  try {
    const initial = target.dataset.uiView;
    const view: ApartmentsView | undefined = initial
      ? JSON.parse(initial)
      : await readView<ApartmentsView>('/ui/api/v1/apartments' + location.search);
    if (view && !target.contains(document.activeElement)) {
      const content = document.createElement('div');
      mount(Apartments, { target: content, props: { view } });
      target.replaceChildren(content);
    }
  } catch {
    // The existing filter form continues to work.
  }
}

void enhanceShell();
const apartments = document.getElementById('fleet-apartments');
if (apartments) void enhanceApartments(apartments);
