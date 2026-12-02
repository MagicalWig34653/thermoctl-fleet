<script lang="ts">
  import {
    Box, ClipboardList, House, KeyRound, LayoutGrid, RefreshCw, Wifi,
  } from '@lucide/svelte';

  export type NavLink = {
    area: string;
    href: string;
    icon: string;
    label: string;
    count: number;
  };

  let { links, active }: { links: NavLink[]; active: string } = $props();

  const icons = new Map([
    ['box', Box], ['tasks', ClipboardList], ['home', House],
    ['key', KeyRound], ['grid', LayoutGrid], ['update', RefreshCw], ['wifi', Wifi],
  ]);
</script>

<div data-fleet-navigation>
  {#each links as link (link.area)}
    {@const Icon = icons.get(link.icon)}
    <a class="nav-link" class:active={active === link.area}
       aria-current={active === link.area ? 'page' : undefined} href={link.href}>
      {#if Icon}<Icon class="size-[18px] text-muted-foreground" aria-hidden="true" />{/if}
      <span>{link.label}</span>
      {#if link.count}
        <span class="count">{link.count}<span class="visually-hidden"> offen</span></span>
      {/if}
    </a>
  {/each}
</div>
