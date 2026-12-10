<script lang="ts">
  import {
    Box, ClipboardList, House, KeyRound, LayoutGrid, Network, RefreshCw, Settings, Users, Wifi,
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
    ['key', KeyRound], ['grid', LayoutGrid], ['network', Network], ['update', RefreshCw],
    ['wifi', Wifi], ['settings', Settings], ['users', Users],
  ]);
  // An unknown name falls back to the grid glyph like fleet/templates/ui/_icons.html, so a
  // missing entry never drops the symbol and pushes the label out of line.
</script>

<div data-fleet-navigation>
  {#each links as link (link.area)}
    {@const Icon = icons.get(link.icon) ?? LayoutGrid}
    <a class="nav-link" class:active={active === link.area}
       aria-current={active === link.area ? 'page' : undefined} href={link.href}>
      <Icon class="size-[18px] text-muted-foreground" aria-hidden="true" />
      <span>{link.label}</span>
      {#if link.count}
        <span class="count">{link.count}<span class="visually-hidden"> offen</span></span>
      {/if}
    </a>
  {/each}
</div>
