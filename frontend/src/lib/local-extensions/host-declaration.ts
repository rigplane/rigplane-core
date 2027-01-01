import { LOCAL_SUPERVISOR_META_NAME } from './manifest';

/** Injected by the embedding host, never by an extension manifest. */
export interface LocalExtensionHostDeclaration {
  version: 1;
  report: boolean;
  language: boolean;
  /** The host supplies connection health and connect/disconnect controls. */
  health?: boolean;
  /**
   * The radio is reached through a station on another computer, so its own
   * speaker is not where the operator sits (MOR-7056). A fact about the
   * connection, not an order: the page decides what follows from it.
   */
  remoteStation?: boolean;
}

export function parseHostDeclaration(value: unknown): LocalExtensionHostDeclaration {
  const declaration = value as Partial<LocalExtensionHostDeclaration> | null;
  const valid = declaration?.version === 1 && typeof declaration.report === 'boolean' && typeof declaration.language === 'boolean';
  return { version: 1, report: valid && declaration.report === true,
    language: valid && declaration.language === true,
    health: valid && declaration.health === true,
    remoteStation: valid && declaration.remoteStation === true };
}

export function readHostDeclaration(doc: Document | undefined = globalThis.document): LocalExtensionHostDeclaration {
  try {
    return parseHostDeclaration(JSON.parse(doc?.querySelector<HTMLMetaElement>(
      `meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`,
    )?.content ?? 'null'));
  } catch {
    return parseHostDeclaration(null);
  }
}
