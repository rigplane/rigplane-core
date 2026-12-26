/**
 * The Memory window (MOR-6204) opens from several places — the memory zone
 * button, the sidebar MEMORY panel, the phone chip — but there is exactly
 * one window: this module owns its open state. The dialog itself lives at
 * the `SemanticRadioSurfaces` root, so every opener reaches the same
 * instance and its single `MemoryBookController`.
 */

let open = $state(false);

/** Whether the Memory window is open. Read in markup so the dialog tracks it. */
export function isMemoryWindowOpen(): boolean {
  return open;
}

/** Opens the Memory window. */
export function openMemoryWindow(): void {
  open = true;
}

/** Closes the Memory window. */
export function closeMemoryWindow(): void {
  open = false;
}
