const STORAGE_KEY = 'rigplane:panel-collapsed';

export function readPanelCollapsed(panelId: string, defaultCollapsed: boolean): boolean {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    const collapsed = stored ? JSON.parse(stored)?.[panelId] : undefined;
    if (typeof collapsed === 'boolean') return collapsed;
  } catch { /* Storage is best-effort. */ }
  return defaultCollapsed;
}

export function savePanelCollapsed(panelId: string, collapsed: boolean): void {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    const data = stored ? JSON.parse(stored) : {};
    data[panelId] = collapsed;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
  } catch { /* Storage is best-effort. */ }
}
