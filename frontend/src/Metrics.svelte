<script lang="ts">
  import { House, ShieldCheck, TriangleAlert, Wifi } from '@lucide/svelte';
  import Card from '$lib/components/ui/card/card.svelte';

  export type PortfolioMetrics = {
    apartment_count: number;
    property_text: string;
    reachable_count: number;
    reachable_foot: string;
    reachable_ok: boolean;
    attention_count: number;
    attention_foot: string;
    attention_ok: boolean;
    backup_count: number;
    backup_foot: string;
    backup_ok: boolean;
  };

  let { metrics: m }: { metrics: PortfolioMetrics } = $props();
  const tiles = $derived([
    { label: 'Wohnungen', value: m.apartment_count, foot: m.property_text, Icon: House },
    { label: 'Erreichbar', value: m.reachable_count, total: m.apartment_count,
      foot: m.reachable_foot, ok: m.reachable_ok, Icon: Wifi },
    { label: 'Handlungsbedarf', value: m.attention_count,
      foot: m.attention_foot, ok: m.attention_ok, Icon: TriangleAlert },
    { label: 'Letzte Sicherungen', value: m.backup_count, total: m.apartment_count,
      foot: m.backup_foot, ok: m.backup_ok, Icon: ShieldCheck },
  ]);
</script>

<div class="metric-cards" data-fleet-metrics>
  {#each tiles as { label, value, total, foot, ok, Icon } (label)}
    <Card class="gap-1 px-4">
      <div class="metric-label text-sm">
        {label} <Icon class="size-4" aria-hidden="true" />
      </div>
      <div class="metric-number">
        {value}{#if total !== undefined} <small>/ {total}</small>{/if}
      </div>
      <p class="metric-foot" class:ok={ok === true} class:warn={ok === false}>{foot}</p>
    </Card>
  {/each}
</div>
