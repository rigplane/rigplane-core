/**
 * MOR-6318: a surface that shows the outcome of its own command claims that
 * command's failure, so the transport does not raise the general error notice
 * next to it. The transport asks; it knows no surface. With no claim held (the
 * surface closed) the general notice appears, so a failure is always shown
 * somewhere.
 */
export interface CommandFailure {
  /** The command's wire name, e.g. `memory_write`. */
  name: string;
  params: Record<string, unknown>;
  /** The server's `error` code; undefined when the reply carried none. */
  code: string | undefined;
}

type Claim = (failure: CommandFailure) => boolean;

const claims = new Set<Claim>();

/** Holds a claim until the returned release is called (idempotent). */
export function claimCommandFailure(claim: Claim): () => void {
  claims.add(claim);
  return () => { claims.delete(claim); };
}

export function isCommandFailureClaimed(failure: CommandFailure): boolean {
  return [...claims].some((claim) => claim(failure));
}
