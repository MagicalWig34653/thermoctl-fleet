<script lang="ts">
  import { Palette } from '@lucide/svelte';
  import Button from '$lib/components/ui/button/button.svelte';

  let dialog: HTMLDialogElement;
  let theme = $state(document.documentElement.dataset.theme || 'system');

  function setTheme(event: Event & { currentTarget: HTMLSelectElement }) {
    theme = event.currentTarget.value;
    const root = document.documentElement;
    if (theme === 'system') delete root.dataset.theme;
    else root.dataset.theme = theme;

    try {
      if (theme === 'system') localStorage.removeItem('fleet-theme');
      else localStorage.setItem('fleet-theme', theme);
    } catch {
      // The selected theme still applies for this page.
    }
  }
</script>

<Button size="icon" variant="ghost" aria-label="Darstellung ändern" onclick={() => dialog.showModal()}>
  <Palette aria-hidden="true" />
</Button>

<dialog bind:this={dialog} class="appearance-dialog" aria-labelledby="appearance-heading">
  <h2 id="appearance-heading">Darstellung</h2>
  <label for="fleet-color-scheme">Farbschema</label>
  <select id="fleet-color-scheme" value={theme} onchange={setTheme}>
    <option value="system">System</option>
    <option value="light">Hell</option>
    <option value="dark">Dunkel</option>
  </select>
  <form method="dialog">
    <Button variant="outline" type="submit">Schließen</Button>
  </form>
</dialog>
