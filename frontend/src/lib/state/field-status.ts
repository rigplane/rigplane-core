import type { FieldAvailability, FieldStatus, ServerState, UnavailableReasonPublic } from '$lib/types/state';
import { t } from '$lib/i18n';

/** MOR-5710: render a profile-declared unavailable reason ("Not available
 *  above 60 MHz") from DATA — same reason-code-on-the-wire pattern as
 *  `messageFromReasonCode`'s toast contract, resolved under
 *  `core.disabledReason.*`. A malformed code or an unknown catalog key must
 *  never tunnel raw text into the UI: both fall through to the plain
 *  `message` channel. */
const REASON_CODE_PATTERN = /^[a-zA-Z][a-zA-Z0-9]*$/;

/** Hz on the wire, the operator's unit in the text: 60000000 -> "60 MHz",
 *  7300000 -> "7.3 MHz", 600 -> "600 Hz". */
function reasonLimitText(limitHz: number | null | undefined): string {
  if (typeof limitHz !== 'number' || !Number.isFinite(limitHz) || limitHz <= 0) return '';
  if (limitHz >= 1_000_000 && limitHz % 1_000 === 0) return `${limitHz / 1_000_000} MHz`;
  if (limitHz % 1_000 === 0) return `${limitHz / 1_000} kHz`;
  return `${limitHz} Hz`;
}

function unavailableReasonText(reason: UnavailableReasonPublic): string | undefined {
  if (!REASON_CODE_PATTERN.test(reason.code)) return undefined;
  const key = `core.disabledReason.${reason.code}`;
  const rendered = t(key, { limit: reasonLimitText(reason.limitHz) });
  return rendered === `[missing:${key}]` || rendered === key ? undefined : rendered;
}


export function getFieldStatus(
  state: ServerState | null,
  publicPath: string,
): FieldStatus | undefined {
  return state?.fieldStatus?.[publicPath];
}

/**
 * Resolve the effective availability of a child path from the most specific
 * ancestor that carries an explicit field-status entry.
 *
 * A grouped family (e.g. `scopeControls`) may be observed/seeded as a whole
 * while its individual leaves (`scopeControls.mode`, …) have no own entry.
 * When the parent is `missing`, the child must inherit that — otherwise an
 * unobserved leaf would resolve to `available` and the UI would present a
 * default (CTR / MID / …) as confirmed. A `stale` parent that has been
 * observed carries a last value (MOR-2425/R29: a control greys only on a
 * real disconnect or structural absence, not on staleness alone), so it
 * resolves to `available` instead of blocking the child. Returns `undefined`
 * when no ancestor carries a status.
 */
function parentAvailability(
  state: ServerState | null,
  publicPath: string,
): { availability: FieldAvailability; status: FieldStatus } | undefined {
  const fieldStatus = state?.fieldStatus;
  if (!fieldStatus) return undefined;
  let prefix = publicPath;
  let dot = prefix.lastIndexOf('.');
  while (dot > 0) {
    prefix = prefix.slice(0, dot);
    const status = fieldStatus[prefix];
    if (status) {
      return { availability: status.freshness === 'stale' && status.observed ? 'available' : status.availability, status };
    }
    dot = prefix.lastIndexOf('.');
  }
  return undefined;
}

function resolveFieldAvailability(
  state: ServerState | null,
  publicPath: string,
): { availability: FieldAvailability; status?: FieldStatus } {
  if (!state) return { availability: 'missing' };
  const status = getFieldStatus(state, publicPath);
  if (!status) {
    // No own entry: inherit from the nearest ancestor that has one. A
    // `missing` parent makes the child unavailable; only when no ancestor
    // carries a status do we treat the leaf as available.
    return parentAvailability(state, publicPath) ?? { availability: 'available' };
  }
  if (status.freshness === 'stale') {
    // A stale-but-observed entry still carries its last value (R29), so it
    // resolves to `available` rather than being blocked.
    if (status.observed) return { availability: 'available', status };
    return { availability: status.availability, status };
  }
  if (status.availability === 'available') {
    // Own entry says available, but a `missing` parent still wins — an
    // unobserved group must not be confirmed via one leaf.
    const parent = parentAvailability(state, publicPath);
    if (parent && parent.availability !== 'available') return parent;
  }
  return { availability: status.availability, status };
}

export function getFieldAvailability(
  state: ServerState | null,
  publicPath: string,
): FieldAvailability {
  return resolveFieldAvailability(state, publicPath).availability;
}

export function getFieldAvailabilityMessage(
  state: ServerState | null,
  publicPath: string,
): FieldStatus['message'] {
  const { availability, status } = resolveFieldAvailability(state, publicPath);
  if (availability === 'available') return undefined;
  if (status?.unavailableReason) {
    const reason = unavailableReasonText(status.unavailableReason);
    if (reason !== undefined) return reason;
  }
  if (status?.unavailableMode) {
    return t('core.disabledReason.unavailableMode', { mode: status.unavailableMode });
  }
  return status?.message;
}

export function isFieldAvailable(
  state: ServerState | null,
  publicPath: string,
): boolean {
  return getFieldAvailability(state, publicPath) === 'available';
}

/**
 * Whether the field carries a freshly observed reading (MOR-4434).
 *
 * The narrow-state table selection must not ride a stale reading: the
 * server already treats a stale narrow observation as unknown
 * (`_observed_receiver_narrow` in `src/rigplane/web/handlers/control.py`
 * returns `None` unless freshness is FRESH), so a frontend that validated
 * against a held stale value would disagree with the backend's admission
 * hint. Same fresh-only predicate `panel-commands.ts`:
 * `observedAvailableField` already uses for dispatch identity — this is
 * its neutral, cross-layer home (`props`, `adapters` and `commands`
 * all read narrow through it; none may import the command layer).
 * Display facts keep the R29 stale-showing `isFieldAvailable` gate;
 * only table selection uses this one.
 */
export function isFieldFreshlyObserved(
  state: ServerState | null,
  publicPath: string,
): boolean {
  const status = getFieldStatus(state, publicPath);
  return status?.observed === true && status.freshness === 'fresh'
    && status.availability === 'available';
}

/**
 * Whether resolved availability is `available` or `stale`.
 *
 * `missing`, `unavailable` and `undeclared` all resolve to false. This
 * preserves `getFieldAvailability`'s legacy no-entry fallback, so a true
 * result is compatibility eligibility, not proof that the backend observed
 * the field. Callers that need observation evidence must inspect
 * `fieldStatus.observed`.
 */
export function isFieldRead(
  state: ServerState | null,
  publicPath: string,
): boolean {
  const availability = getFieldAvailability(state, publicPath);
  return availability === 'available' || availability === 'stale';
}

export function areFieldsAvailable(
  state: ServerState | null,
  publicPaths: readonly string[],
): boolean {
  return publicPaths.every((path) => isFieldAvailable(state, path));
}

export function isAnyFieldAvailable(
  state: ServerState | null,
  publicPaths: readonly string[],
): boolean {
  return publicPaths.some((path) => isFieldAvailable(state, path));
}
