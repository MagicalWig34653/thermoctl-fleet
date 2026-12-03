<script lang="ts">
  import { ChevronRight, House, Search } from '@lucide/svelte';
  import Button from '$lib/components/ui/button/button.svelte';
  import Input from '$lib/components/ui/input/input.svelte';

  type Option = { value: string; label: string; selected: boolean };
  type Row = {
    apartment_id: string;
    href: string;
    label: string | null;
    status_label: string;
    property_name: string | null;
    last_contact_text: string;
    floor: string | null;
    tone: string;
    storage_label: string;
    storage_tone: string;
  };

  export type ApartmentsView = {
    rows: Row[];
    query: string;
    property_options: Option[];
    state_options: Option[];
    total_count: number;
  };

  let { view }: { view: ApartmentsView } = $props();
  const filters = $derived([
    { name: 'property', label: 'Liegenschaft filtern', options: view.property_options },
    { name: 'state', label: 'Zustand filtern', options: view.state_options },
  ]);
  const filtered = $derived(
    view.query || filters.some(({ options }) => options.some(o => o.selected && o.value)),
  );
</script>

<div data-fleet-apartments>
  <form class="toolbar" method="get" action="/ui/apartments" role="search">
    <label class="search" for="apartments-q">
      <Search aria-hidden="true" />
      <Input
        id="apartments-q"
        name="q"
        value={view.query}
        placeholder="Wohnung oder Adresse suchen …"
        aria-label="Wohnungen durchsuchen"
        autocomplete="off"
      />
    </label>
    {#each filters as { name, label, options } (name)}
      <select
        id="apartments-{name}"
        {name}
        aria-label={label}
        value={options.find(option => option.selected)?.value ?? ''}
        onchange={(event) => event.currentTarget.form?.requestSubmit()}
      >
        {#each options as option}
          <option value={option.value}>{option.label}</option>
        {/each}
      </select>
    {/each}
    <Button type="submit">Filtern</Button>
  </form>

  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th scope="col">Wohnung</th>
          <th scope="col">Liegenschaft</th>
          <th scope="col">Status</th>
          <th scope="col">Datenträger</th>
          <th scope="col">Letzte Meldung</th>
          <th scope="col"><span class="visually-hidden">Details</span></th>
        </tr>
      </thead>
      <tbody>
        {#each view.rows as row (row.apartment_id)}
          <tr>
            <td>
              <a class="unit-title row-link" href={row.href} title={row.apartment_id}>
                <span class="unit-icon"><House aria-hidden="true" /></span>
                <span>{row.label || row.apartment_id}{#if row.floor}<small>{row.floor}</small>{/if}</span>
              </a>
            </td>
            <td class="muted-cell">{row.property_name || 'Ohne Liegenschaft'}</td>
            <td class="status-cell">
              <span class="badge {row.tone}">
                <span aria-hidden="true">{row.tone === 'error' ? '!' : row.tone === 'warn' ? '◔' : '✓'}</span>
                {row.status_label}
              </span>
            </td>
            <td class="storage-cell">
              <span class="cell-label">Datenträger</span>
              <span class="badge {row.storage_tone}">
                <span aria-hidden="true">{row.storage_tone === 'error' ? '!' : row.storage_tone === 'warn' ? '◔' : row.storage_tone === 'gray' ? '–' : '✓'}</span>
                {row.storage_label}
              </span>
            </td>
            <td class="muted">{row.last_contact_text}</td>
            <td class="chevron-cell"><a href={row.href} tabindex="-1" aria-hidden="true"><ChevronRight /></a></td>
          </tr>
        {:else}
          <tr><td colspan="6" class="empty">
            {filtered ? 'Keine Wohnung entspricht dieser Suche.' : 'Noch keine Wohnungen eingerichtet.'}
          </td></tr>
        {/each}
      </tbody>
    </table>
  </div>
  <p class="tiny muted results-count">
    {view.rows.length} von {view.total_count} {view.total_count === 1 ? 'Wohnung' : 'Wohnungen'}
    {#if filtered} · <a href="/ui/apartments">Filter zurücksetzen</a>{/if}
  </p>
</div>
