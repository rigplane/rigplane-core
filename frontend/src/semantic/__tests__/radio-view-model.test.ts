import { describe, expect, it } from 'vitest';
import { validateRadioViewModel, type RadioViewModel } from '../radio-view-model';
import { topologyFixtures, withMeters, withModeFilter, withFilterPassband } from '../fixtures/topologies';
import { CAPE_CORAL, memoryTagFixture } from '$lib/runtime/props/__tests__/support/memory-tag-fixture';

function valid(): RadioViewModel {
  return {
    topologyId: '1/single',
    vfoScheme: 'single',
    activeReceiver: { status: 'known', receiver: 'MAIN' },
    vfos: [{
      receiver: 'MAIN', slot: { kind: 'unslotted' }, label: 'MAIN', frequencyHz: 14195000,
      mode: 'USB', filter: 'WIDE', isActive: true, isActiveSlot: true, isTxTarget: true,
    }],
    split: { status: 'known', value: false },
    dualWatch: { status: 'known', value: false },
    txTarget: { status: 'known', receiver: 'MAIN', slot: { kind: 'unslotted' }, frequencyHz: 14195000 },
    txPermit: { status: 'allowed', band: '20m' },
    scope: {
      hardwareScope: { structural: true, operational: true },
      audioFftScope: { structural: false, operational: false },
    },
    disabledReasons: [],
  };
}

describe('VFO display facet', () => {
  const display = {
    frequencyHz: { state: 'stale', value: 0 },
    mode: { state: 'current', value: 'USB' },
    filter: { state: 'unsupported' },
  };
  const withDisplay = (facet: unknown) => {
    const base = valid();
    return { ...base, vfos: [{ ...base.vfos[0], display: facet }] };
  };
  it('round-trips the opt-in facet and preserves the legacy shape', () => {
    expect(validateRadioViewModel(valid())).toEqual(valid());
    expect(validateRadioViewModel(withDisplay(display))).toEqual(withDisplay(display));
    expect(validateRadioViewModel(withDisplay({ ...display,
      frequencyHz: { state: 'unknown', reason: 'identity-unresolved' },
    })).vfos[0].frequencyHz).toBe(14195000);
  });
  it.each([
    null, {}, { ...display, rawState: {} }, { ...display, mode: undefined },
    { ...display, frequencyHz: { state: 'stale', value: null } },
    { ...display, frequencyHz: { state: 'current', value: NaN } },
    { ...display, frequencyHz: { state: 'current', value: false } },
    { ...display, mode: { state: 'current', value: 1 } },
    { ...display, filter: { state: 'stale', value: 1 } },
    { ...display, mode: { state: 'unknown', reason: 'guessed' } },
    { ...display, filter: { state: 'unsupported', value: 'FIL1' } },
  ])('rejects malformed facet %#', (facet) => {
    expect(() => validateRadioViewModel(withDisplay(facet))).toThrow(TypeError);
  });
});

describe('validateRadioViewModel', () => {
  it.each(['The radio refused to report this field.', null, ''])('round-trips typed availability message %j', (message) => {
    const view = valid();
    const availability = { structural: true, operational: false, message };
    view.scope.hardwareScope = availability;
    expect(validateRadioViewModel(view).scope.hardwareScope).toEqual(availability);
  });

  it.each([1, false, {}, []])('rejects malformed availability message %j', (message) => {
    const view = valid();
    expect(() => validateRadioViewModel({ ...view, scope: { ...view.scope,
      hardwareScope: { structural: true, operational: false, message },
    } })).toThrow(TypeError);
  });
  it('accepts a well-formed view model and round-trips it unchanged', () => {
    const model = valid();
    expect(validateRadioViewModel(model)).toEqual(model);
  });

  const receiverIndicator = (receiver: 'MAIN' | 'SUB' = 'MAIN') => ({
    receiver,
    availability: { structural: true, operational: true },
    sMeter: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    bandwidthHz: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    agcMode: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    nbActive: { reading: { status: 'known' as const, value: false }, availability: { structural: true, operational: true } },
    nrActive: { reading: { status: 'known' as const, value: false }, availability: { structural: true, operational: true } },
    notchMode: { reading: { status: 'known' as const, value: 'off' as const }, availability: { structural: true, operational: true } },
    attenuator: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    preamp: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    rfGain: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    digiSel: { reading: { status: 'known' as const, value: false }, availability: { structural: true, operational: true } },
    ipPlus: { reading: { status: 'known' as const, value: false }, availability: { structural: true, operational: true } },
  });

  it('round-trips receiver indicators without collapsing known numeric zero or boolean false', () => {
    const model = validateRadioViewModel({ ...valid(), receiverIndicators: [receiverIndicator()] });
    expect(model.receiverIndicators?.[0].sMeter.reading).toEqual({ status: 'known', value: 0 });
    expect(model.receiverIndicators?.[0].nbActive.reading).toEqual({ status: 'known', value: false });
    expect(model.receiverIndicators?.[0].digiSel.reading).toEqual({ status: 'known', value: false });
  });

  it('round-trips the optional squelch level fact and rejects a non-number', () => {
    const level = validateRadioViewModel({ ...valid(), receiverIndicators: [{
      ...receiverIndicator(),
      squelch: { reading: { status: 'known' as const, value: 0 }, availability: { structural: true, operational: true } },
    }] });
    expect(level.receiverIndicators?.[0].squelch?.reading).toEqual({ status: 'known', value: 0 });
    expect(validateRadioViewModel({ ...valid(), receiverIndicators: [receiverIndicator()] })
      .receiverIndicators?.[0]).not.toHaveProperty('squelch');
    expect(() => validateRadioViewModel({ ...valid(), receiverIndicators: [{
      ...receiverIndicator(),
      squelch: { reading: { status: 'known' as const, value: true }, availability: { structural: true, operational: true } },
    }] })).toThrow(TypeError);
  });

  const MAIN_S_SOURCE = {
    providerGeneration: 7, scope: 'receiver' as const, receiver: 'MAIN' as const, path: 'main.sMeter' as const,
  };
  const SUB_S_SOURCE = {
    providerGeneration: 7, scope: 'receiver' as const, receiver: 'SUB' as const, path: 'sub.sMeter' as const,
  };
  const withReceiverSource = (receiver: 'MAIN' | 'SUB', source: unknown) => {
    const indicator = receiverIndicator(receiver);
    return { ...valid(), receiverIndicators: [{
      ...indicator, sMeter: { ...indicator.sMeter, source },
    }] };
  };

  it('preserves omitted, null, and exact receiver-owned S-meter sources', () => {
    expect(validateRadioViewModel({ ...valid(), receiverIndicators: [receiverIndicator()] })
      .receiverIndicators![0].sMeter).not.toHaveProperty('source');
    expect(validateRadioViewModel(withReceiverSource('MAIN', null))
      .receiverIndicators![0].sMeter.source).toBeNull();
    expect(validateRadioViewModel(withReceiverSource('MAIN', MAIN_S_SOURCE))
      .receiverIndicators![0].sMeter.source).toEqual(MAIN_S_SOURCE);
    expect(validateRadioViewModel(withReceiverSource('SUB', SUB_S_SOURCE))
      .receiverIndicators![0].sMeter.source).toEqual(SUB_S_SOURCE);
  });

  it.each([
    { kind: 'engineering', unit: 'db' }, { kind: 'raw' }, { kind: 'unknown' },
  ] as const)('round-trips receiver S-meter domain %j', (domain) => {
    const indicator = receiverIndicator();
    const model = validateRadioViewModel({
      ...valid(), receiverIndicators: [{
        ...indicator, sMeter: { ...indicator.sMeter, domain },
      }],
    });
    expect(model.receiverIndicators![0].sMeter.domain).toEqual(domain);
  });

  it.each([
    { kind: 'engineering', unit: 'ratio' },
    { kind: 'engineering' },
    { kind: 'raw', unit: 'db' },
    { kind: 'unknown', source: 'guess' },
    { kind: 'mystery' },
  ])('rejects malformed receiver S-meter domain %j', (domain) => {
    const indicator = receiverIndicator();
    expect(() => validateRadioViewModel({
      ...valid(), receiverIndicators: [{
        ...indicator, sMeter: { ...indicator.sMeter, domain },
      }],
    })).toThrow(TypeError);
  });

  it('preserves omitted legacy station domain and validates explicit station signal domain', () => {
    const legacy = withMeters(topologyFixtures['1/single']);
    expect(validateRadioViewModel(legacy).meters!.signal).not.toHaveProperty('domain');

    const explicit = {
      ...legacy,
      meters: {
        ...legacy.meters!,
        signal: { ...legacy.meters!.signal, domain: { kind: 'engineering', unit: 'db' } },
      },
    } as const;
    expect(validateRadioViewModel(explicit).meters!.signal.domain)
      .toEqual({ kind: 'engineering', unit: 'db' });
    expect(() => validateRadioViewModel({
      ...legacy,
      meters: {
        ...legacy.meters!,
        signal: { ...legacy.meters!.signal, domain: { kind: 'engineering', unit: 'w' } },
      },
    })).toThrow(TypeError);
  });

  it.each([
    ['unsafe generation', { ...MAIN_S_SOURCE, providerGeneration: Number.MAX_SAFE_INTEGER + 1 }],
    ['extra key', { ...MAIN_S_SOURCE, provider: 'rigctld' }],
    ['radio scope', { ...MAIN_S_SOURCE, scope: 'radio', receiver: null }],
    ['null receiver', { ...MAIN_S_SOURCE, receiver: null }],
    ['wrong path', { ...MAIN_S_SOURCE, path: 'sub.sMeter' }],
    ['cross-owner source', SUB_S_SOURCE],
  ])('rejects %s on a MAIN receiver S-meter', (_label, source) => {
    expect(() => validateRadioViewModel(withReceiverSource('MAIN', source))).toThrow(TypeError);
  });

  it('accepts and preserves the exact pre-MOR-2309 receiver RF payload shape', () => {
    const legacy = { ...receiverIndicator(), rfState: 'receiving' as const };
    const model = validateRadioViewModel({ ...valid(), receiverIndicators: [legacy] });
    expect(model.receiverIndicators?.[0]).toEqual(legacy);
  });

  it('rejects duplicate receiver-indicator entries and extra raw keys', () => {
    expect(() => validateRadioViewModel({
      ...valid(), receiverIndicators: [receiverIndicator(), receiverIndicator()],
    })).toThrow(TypeError);
    expect(() => validateRadioViewModel({
      ...valid(), receiverIndicators: [{ ...receiverIndicator(), rawState: { ptt: false } }],
    })).toThrow(TypeError);
  });

  const fact = <T>(value: T, structural = true, operational = true) => ({
    reading: operational ? { status: 'known' as const, value } : { status: 'unknown' as const },
    availability: { structural, operational },
  });

  const radioWideIndicators = () => ({
    rfState: 'receiving' as const, antenna: fact(1),
    atu: fact<'off' | 'on' | 'tuning'>('off'),
    dialLock: fact(false),
    ritActive: fact(false), ritOffset: fact(0),
    xitActive: fact(true), xitOffset: fact(0),
    actions: {
      main: { structural: true, operational: true },
      sub: { structural: true, operational: false },
      equalize: { structural: true, operational: true },
      swap: { structural: true, operational: true },
    },
  });

  it('round-trips the singleton radio-wide contract without collapsing false or zero', () => {
    const model = validateRadioViewModel({
      ...valid(), radioWideIndicators: radioWideIndicators(),
    });
    expect(model.radioWideIndicators?.antenna.reading).toEqual({ status: 'known', value: 1 });
    expect(model.radioWideIndicators?.dialLock.reading).toEqual({ status: 'known', value: false });
    expect(model.radioWideIndicators?.ritActive.reading).toEqual({ status: 'known', value: false });
    expect(model.radioWideIndicators?.ritOffset.reading).toEqual({ status: 'known', value: 0 });
    expect(model.radioWideIndicators?.actions.sub).toEqual({ structural: true, operational: false });
  });

  it('rejects undeclared radio-wide fields and malformed action availability', () => {
    expect(() => validateRadioViewModel({
      ...valid(), radioWideIndicators: { ...radioWideIndicators(), rawState: {} },
    })).toThrow(TypeError);
    expect(() => validateRadioViewModel({
      ...valid(),
      radioWideIndicators: {
        ...radioWideIndicators(),
        dialLock: fact('yes'),
      },
    })).toThrow(TypeError);
    expect(() => validateRadioViewModel({
      ...valid(),
      radioWideIndicators: {
        ...radioWideIndicators(),
        actions: {
          ...radioWideIndicators().actions,
          equalize: { structural: 'yes', operational: true },
        },
      },
    })).toThrow(TypeError);
    expect(() => validateRadioViewModel({
      ...valid(),
      radioWideIndicators: {
        ...radioWideIndicators(),
        actions: {
          ...radioWideIndicators().actions,
          split: { structural: true, operational: true },
        },
      },
    })).toThrow(TypeError);
  });

  it('accepts an unknown txTarget with its reason preserved', () => {
    const model = {
      ...valid(),
      vfos: [{ ...valid().vfos[0], isTxTarget: false }],
      txTarget: { status: 'unknown', reason: 'stale' },
      txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
    };
    expect(validateRadioViewModel(model).txTarget).toEqual({ status: 'unknown', reason: 'stale' });
  });

  it('accepts a denied and an unknown txPermit distinctly', () => {
    const denied = validateRadioViewModel({
      ...valid(), txPermit: { status: 'denied', reason: 'outside-configured-ranges' },
    });
    const unknown = validateRadioViewModel({
      ...valid(),
      vfos: [{ ...valid().vfos[0], isTxTarget: false }],
      txTarget: { status: 'unknown', reason: 'not-observed' },
      txPermit: { status: 'unknown', reason: 'ranges-unconfigured' },
    });
    expect(denied.txPermit.status).toBe('denied');
    expect(unknown.txPermit.status).toBe('unknown');
    expect(denied.txPermit).not.toEqual(unknown.txPermit);
  });

  // ── B1 (review cycle 1): ActiveRx, MOR-988 §3.2 verbatim ─────────────────
  it('accepts an unknown activeReceiver — never fabricates MAIN', () => {
    expect(validateRadioViewModel({ ...valid(), activeReceiver: { status: 'unknown' } }).activeReceiver)
      .toEqual({ status: 'unknown' });
  });

  it('rejects an activeReceiver with neither known nor unknown status', () => {
    expect(() => validateRadioViewModel({ ...valid(), activeReceiver: { status: 'stale' } })).toThrow(TypeError);
  });

  // ── B2 (review cycle 1): split/dualWatch are independent BooleanFacts ────
  it('accepts split and dualWatch true at the same time (the combination the old enum could not represent)', () => {
    const model = validateRadioViewModel({
      ...valid(), split: { status: 'known', value: true }, dualWatch: { status: 'known', value: true },
    });
    expect(model.split).toEqual({ status: 'known', value: true });
    expect(model.dualWatch).toEqual({ status: 'known', value: true });
  });

  it('accepts split known while dualWatch is unknown, independently', () => {
    const model = validateRadioViewModel({
      ...valid(), split: { status: 'known', value: true }, dualWatch: { status: 'unknown' },
    });
    expect(model.split).toEqual({ status: 'known', value: true });
    expect(model.dualWatch).toEqual({ status: 'unknown' });
  });

  it('rejects a BooleanFact with a non-boolean value', () => {
    expect(() => validateRadioViewModel({ ...valid(), split: { status: 'known', value: 'yes' } })).toThrow(TypeError);
  });

  // ── B3 (review cycle 1): VfoSlot — slotted/unslotted/unknown ─────────────
  it('accepts a slotted VFO slot with an A/B id', () => {
    const model = validateRadioViewModel({
      ...valid(),
      vfos: [{ ...valid().vfos[0], slot: { kind: 'slotted', id: 'B' } }],
      txTarget: { status: 'known', receiver: 'MAIN', slot: { kind: 'slotted', id: 'B' }, frequencyHz: 14195000 },
    });
    expect(model.vfos[0].slot).toEqual({ kind: 'slotted', id: 'B' });
  });

  it('accepts an unknown VFO slot distinct from unslotted (never conflates "no A/B" with "not observed")', () => {
    const model = validateRadioViewModel({
      ...valid(), vfos: [{ ...valid().vfos[0], slot: { kind: 'unknown' }, isTxTarget: false }],
    });
    expect(model.vfos[0].slot).toEqual({ kind: 'unknown' });
    expect(model.vfos[0].slot).not.toEqual({ kind: 'unslotted' });
  });

  it('rejects a slotted VFO slot carrying an extra key', () => {
    expect(() => validateRadioViewModel({
      ...valid(), vfos: [{ ...valid().vfos[0], slot: { kind: 'slotted', id: 'A', extra: 1 } }],
    })).toThrow(TypeError);
  });

  it('rejects a VFO slot with an unrecognized kind', () => {
    expect(() => validateRadioViewModel({
      ...valid(), vfos: [{ ...valid().vfos[0], slot: { kind: 'bogus' } }],
    })).toThrow(TypeError);
  });

  // ── V1a (review cycle 1): fail-open cross-field check ────────────────────
  // Every per-field check alone accepts this object — only the cross-field
  // guard rejects it. Removing that guard would make this test fail (a
  // mutation-kill proof, since no mutation tool is wired into this repo).
  //
  // C1 (review cycle 2): the fixture below deliberately clears isTxTarget so
  // this object violates ONLY the fail-open invariant — nothing else about it
  // is invalid. If the V1a check were deleted, every remaining per-field and
  // V1b check would accept this object and validateRadioViewModel would
  // return normally, so this specific test — not some other guard — is what
  // would go red.
  it('rejects txPermit "allowed" while txTarget is unknown (fail-open) — isolated from the V1b guard', () => {
    const smuggled = {
      ...valid(),
      vfos: [{ ...valid().vfos[0], isTxTarget: false }],
      txTarget: { status: 'unknown', reason: 'not-observed' },
      txPermit: { status: 'allowed', band: '20m' },
    };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('still accepts txPermit "allowed" when txTarget is known (the V1a guard must not over-block the legal case)', () => {
    expect(() => validateRadioViewModel(valid())).not.toThrow();
  });

  // ── V1b (review cycle 1): isTxTarget must match the known txTarget ───────
  it('rejects isTxTarget=true on a VFO whose receiver does not match a known txTarget', () => {
    const smuggled = {
      ...valid(),
      txTarget: { status: 'known', receiver: 'MAIN', slot: { kind: 'unslotted' }, frequencyHz: 14195000 },
      vfos: [{ ...valid().vfos[0], receiver: 'SUB', isTxTarget: true }],
    };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects isTxTarget=true on any VFO when txTarget is unknown', () => {
    const smuggled = {
      ...valid(),
      txTarget: { status: 'unknown', reason: 'not-observed' },
      txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
      vfos: [{ ...valid().vfos[0], isTxTarget: true }],
    };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects isTxTarget=true on the matching receiver but the wrong slot', () => {
    const smuggled = {
      ...valid(),
      vfoScheme: 'ab' as const,
      txTarget: { status: 'known', receiver: 'MAIN', slot: { kind: 'slotted', id: 'A' }, frequencyHz: 14195000 },
      vfos: [{ ...valid().vfos[0], slot: { kind: 'slotted' as const, id: 'B' as const }, isTxTarget: true }],
    };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('accepts isTxTarget=true only on the VFO whose receiver AND slot both match', () => {
    const legal = {
      ...valid(),
      vfoScheme: 'ab' as const,
      txTarget: { status: 'known', receiver: 'MAIN', slot: { kind: 'slotted', id: 'A' }, frequencyHz: 14195000 },
      vfos: [
        { ...valid().vfos[0], slot: { kind: 'slotted' as const, id: 'A' as const }, isTxTarget: true },
        {
          ...valid().vfos[0], slot: { kind: 'slotted' as const, id: 'B' as const },
          // MOR-1335: a receiver has at most ONE active slot, so the second
          // position of the same receiver cannot claim it (nor `isActive`).
          isActive: false, isActiveSlot: false, isTxTarget: false,
        },
      ],
    };
    expect(() => validateRadioViewModel(legal)).not.toThrow();
  });

  // ── MOR-1335 (G4): the per-receiver active-slot fact ─────────────────────
  //
  // `isActiveSlot` is what the VFO surface gates per-digit TUNING on, and the
  // tune intent is receiver-scoped (`set_freq {receiver}` writes that
  // receiver's active VFO). Two invariants make "at most one tunable tile per
  // receiver, and it is the one the radio would actually write" a checked
  // property of the vocabulary rather than a convention of one adapter.
  const slotted = (id: 'A' | 'B', receiver: 'MAIN' | 'SUB', over: Record<string, unknown> = {}) => ({
    ...valid().vfos[0], receiver, slot: { kind: 'slotted' as const, id },
    label: `${receiver} ${id}`, isActive: false, isActiveSlot: false, isTxTarget: false, ...over,
  });
  const dual = (vfos: unknown[]) => ({
    ...valid(), topologyId: '2/main_sub', vfoScheme: 'main_sub' as const, vfos,
    txTarget: { status: 'unknown', reason: 'not-observed' },
    txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
  });

  it('rejects isActive=true on a VFO that is not its own receiver\'s active slot', () => {
    // The wrong-VFO dispatch shape: the radio says MAIN is active, the model
    // says MAIN B is the active VFO *and* that MAIN's active slot is A.
    const smuggled = dual([
      slotted('A', 'MAIN', { isActiveSlot: true }),
      slotted('B', 'MAIN', { isActive: true }),
    ]);
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects two active slots on the SAME receiver', () => {
    const smuggled = dual([
      slotted('A', 'MAIN', { isActiveSlot: true }),
      slotted('B', 'MAIN', { isActiveSlot: true }),
    ]);
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('accepts one active slot PER RECEIVER — the whole point of the fact', () => {
    const legal = dual([
      slotted('A', 'MAIN', { isActive: true, isActiveSlot: true }),
      slotted('B', 'MAIN'),
      slotted('A', 'SUB'),
      // SUB's active slot, while MAIN is the active RECEIVER: `isActiveSlot`
      // without `isActive` is exactly the state `isActive` alone could not say.
      slotted('B', 'SUB', { isActiveSlot: true }),
    ]);
    const view = validateRadioViewModel(legal);
    expect(view.vfos.filter((v) => v.isActiveSlot).map((v) => v.label)).toEqual(['MAIN A', 'SUB B']);
    expect(view.vfos.filter((v) => v.isActive).map((v) => v.label)).toEqual(['MAIN A']);
  });

  it('accepts a receiver with NO active slot — unobserved fails closed, never guessed', () => {
    const legal = dual([
      slotted('A', 'MAIN', { isActive: true, isActiveSlot: true }),
      slotted('B', 'MAIN'),
      slotted('A', 'SUB'),
      slotted('B', 'SUB'),
    ]);
    expect(validateRadioViewModel(legal).vfos.filter((v) => v.receiver === 'SUB' && v.isActiveSlot))
      .toEqual([]);
  });

  // ── Rejects a fixture that smuggles a raw capability object or module path ──
  it('rejects a top-level raw capabilities array smuggled onto the model', () => {
    const smuggled = { ...valid(), capabilities: ['scope', 'audio', 'tx'] };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects a module path smuggled onto the model', () => {
    const smuggled = { ...valid(), modulePath: '$lib/runtime/frontend-runtime' };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects a raw capability object smuggled into scope', () => {
    const smuggled = {
      ...valid(),
      scope: { ...valid().scope, raw: { scope: true, audioFftAvailable: true } },
    };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  it('rejects an unexpected key inside a VFO entry', () => {
    const smuggled = { ...valid(), vfos: [{ ...valid().vfos[0], capabilityTags: ['tx'] }] };
    expect(() => validateRadioViewModel(smuggled)).toThrow(TypeError);
  });

  // ── Structural rejection per field ──────────────────────────────────────
  it('rejects a non-object', () => {
    expect(() => validateRadioViewModel(null)).toThrow(TypeError);
    expect(() => validateRadioViewModel('1/single')).toThrow(TypeError);
  });

  it('rejects an invalid vfoScheme', () => {
    expect(() => validateRadioViewModel({ ...valid(), vfoScheme: 'quad' })).toThrow(TypeError);
  });

  it('rejects a txTarget with neither known nor unknown status', () => {
    expect(() => validateRadioViewModel({ ...valid(), txTarget: { status: 'stale' } })).toThrow(TypeError);
  });

  it('rejects a txPermit reason that does not belong to its status', () => {
    // 'tx-target-unknown' is a valid reason for 'unknown', not 'denied'.
    expect(() => validateRadioViewModel({
      ...valid(), txPermit: { status: 'denied', reason: 'tx-target-unknown' },
    })).toThrow(TypeError);
  });

  it('rejects a non-boolean Availability field', () => {
    expect(() => validateRadioViewModel({
      ...valid(),
      scope: { ...valid().scope, hardwareScope: { structural: 'yes', operational: true } },
    })).toThrow(TypeError);
  });

  it('rejects a disabledReasons entry with an unknown code', () => {
    expect(() => validateRadioViewModel({
      ...valid(), disabledReasons: [{ field: 'txTarget', code: 'operator-error' }],
    })).toThrow(TypeError);
  });
});


describe('receiver RF gain display facet validation', () => {
  function withDisplay(display: unknown): RadioViewModel {
    const field = { reading: { status: 'unknown' }, availability: { structural: true, operational: false } };
    return { ...valid(), receiverIndicators: [{
      receiver: 'MAIN', availability: field.availability,
      sMeter: field, bandwidthHz: field, agcMode: field, nbActive: field, nrActive: field,
      notchMode: field, attenuator: field, preamp: field, digiSel: field, ipPlus: field,
      rfGain: { ...field, display },
    }] } as RadioViewModel;
  }
  it.each([
    { state: 'current', value: 0 }, { state: 'stale', value: 0.75 },
    { state: 'unknown', reason: 'not-observed' }, { state: 'unsupported' },
  ])('round-trips typed RF gain display %j without changing strict facts', (display) => {
    const view = withDisplay(display);
    expect(validateRadioViewModel(view)).toEqual(view);
  });
  it.each([
    { state: 'current', value: false }, { state: 'stale', value: Infinity },
    { state: 'current' }, { state: 'unknown' }, { state: 'unknown', reason: 'made-up' },
    { state: 'unknown', reason: 'not-observed', value: 0 }, { state: 'unsupported', value: 0 },
    { state: 'stale', value: 0, permitted: true },
  ])('rejects malformed display %j', (display) => {
    expect(() => validateRadioViewModel(withDisplay(display))).toThrow();
  });
  it('keeps unmigrated receiver fields strict rather than accepting arbitrary display facets', () => {
    const view = withDisplay({ state: 'current', value: 0 });
    Object.assign(view.receiverIndicators![0].sMeter, { display: { state: 'stale', value: 0 } });
    expect(() => validateRadioViewModel(view)).toThrow();
  });
});


describe('MOR-2374 strict filter contract', () => {
  const configuration = {
    slots: [{ filter: 1, label: 'FIL1', factoryWidthHz: 2400 }, { filter: 2, label: 'FIL2', factoryWidthHz: null }],
    fixed: false, minHz: 50, maxHz: 3600, stepHz: 50,
    segments: [{ hzMin: 50, hzMax: 500, stepHz: 50, indexMin: 0 }], table: [50, 100],
  };
  const model = () => {
    const v = withFilterPassband(withModeFilter(valid()));
    return { ...v, modeFilter: { ...v.modeFilter!, activeFilterConfiguration: configuration },
      filterPassband: { ...v.filterPassband!, dataModeChoices: [{ value: 0, label: 'OFF' }, { value: 1, label: 'D1' }] } };
  };
  it('accepts populated and unavailable forms', () => {
    expect(validateRadioViewModel(model())).toEqual(model());
    const unlabeled = model();
    const metadata = { ...unlabeled, filterPassband: { ...unlabeled.filterPassband, dataModeChoices: [{ value: 0, label: null }] } };
    expect(validateRadioViewModel(metadata)).toEqual(metadata);
    const v = model();
    const unavailable = { ...v, modeFilter: { ...v.modeFilter, activeFilterConfiguration: null },
      filterPassband: { ...v.filterPassband, dataModeChoices: [] } };
    expect(validateRadioViewModel(unavailable)).toEqual(unavailable);
  });
  it.each([
    undefined, null, [{ value: 1, label: 'D1' }], [{ value: 0, label: '' }],
    [{ value: 0, label: 'OFF', raw: true }], [{ value: 0, label: 'OFF' }, { value: 0, label: 'D1' }],
    [{ value: -1, label: 'OFF' }], [{ value: NaN, label: 'OFF' }],
    [0, 1, 2, 3, 4].map(value => ({ value, label: 'D' + value })),
  ])('rejects malformed DATA vocabulary %#', (dataModeChoices) => {
    const v = model();
    expect(() => validateRadioViewModel({ ...v, filterPassband: { ...v.filterPassband, dataModeChoices } })).toThrow(TypeError);
  });
  it.each([
    undefined, {}, { ...configuration, raw: true }, { ...configuration, fixed: 1 },
    { ...configuration, slots: [{ filter: 0, label: 'FIL1', factoryWidthHz: 1 }] },
    { ...configuration, slots: [{ filter: 1, label: ' ', factoryWidthHz: 1 }] },
    { ...configuration, slots: [{ filter: 1, label: 'FIL1', factoryWidthHz: -1 }] },
    { ...configuration, minHz: NaN }, { ...configuration, maxHz: Infinity },
    { ...configuration, minHz: 4000 }, { ...configuration, stepHz: 0 },
    { ...configuration, table: [100, 100] }, { ...configuration, table: [-1] },
    { ...configuration, segments: [{ hzMin: 100, hzMax: 50, stepHz: 10, indexMin: 0 }] },
    { ...configuration, segments: [{ hzMin: 50, hzMax: 100, stepHz: 10, indexMin: 0, raw: true }] },
  ])('rejects malformed configuration %#', (activeFilterConfiguration) => {
    const v = model();
    expect(() => validateRadioViewModel({ ...v, modeFilter: { ...v.modeFilter, activeFilterConfiguration } })).toThrow(TypeError);
  });
});

describe('selected-slot marker (MOR-5388)', () => {
  // The relative selected readout is the active row; A and B are
  // frequency-only rows beside it.
  function withSlotRows(a: object, b: object): RadioViewModel {
    const base = valid();
    const row = (id: 'A' | 'B', extra: object) => ({
      receiver: 'MAIN' as const, slot: { kind: 'slotted' as const, id }, label: `MAIN ${id}`,
      frequencyHz: 7100000, mode: null, filter: null,
      isActive: false, isActiveSlot: false, isTxTarget: false, ...extra,
    });
    return {
      ...base,
      vfos: [
        { ...base.vfos[0], slot: { kind: 'relative', role: 'selected' }, label: 'Selected VFO', isTxTarget: false },
        row('A', a), row('B', b),
      ],
      txTarget: { status: 'unknown', reason: 'unsupported' },
      txPermit: { status: 'unknown', reason: 'tx-target-unknown' },
    } as RadioViewModel;
  }

  it('accepts one marker on a slotted row that is not the active slot', () => {
    expect(validateRadioViewModel(withSlotRows({ isSelectedSlot: true }, {})).vfos[1].isSelectedSlot).toBe(true);
    expect(validateRadioViewModel(withSlotRows({}, {})).vfos[1]).not.toHaveProperty('isSelectedSlot');
  });

  it.each([
    ['two markers on one receiver', { isSelectedSlot: true }, { isSelectedSlot: true }],
    ['a marker that is false instead of absent', { isSelectedSlot: false }, {}],
    ['a marker on the active slot', { isSelectedSlot: true, isActiveSlot: true }, {}],
  ])('rejects %s', (_name, a, b) => {
    expect(() => validateRadioViewModel(withSlotRows(a, b))).toThrow(TypeError);
  });
});

describe('memory tag forms (MOR-5853)', () => {
  const withTag = (memoryTag: unknown) => ({ ...valid(), memoryTag });
  const { forms, ...fields } = memoryTagFixture(CAPE_CORAL);

  it('round-trips the tag the one derivation builds', () => {
    expect(validateRadioViewModel(withTag({ ...fields, forms })).memoryTag).toEqual({ ...fields, forms });
  });

  it.each([
    ['a tag without forms', fields],
    ['no forms at all', { ...fields, forms: [] }],
    ['forms that are not strings', { ...fields, forms: ['MEM 25', 25] }],
    ['a first form other than text', { ...fields, forms: ['MEM 25', 'M25'] }],
    ['forms that grow instead of shrink', { ...fields, forms: ['MEM 25 · Cape Coral', 'M25', 'MEM 25'] }],
  ])('rejects %s', (_name, memoryTag) => {
    expect(() => validateRadioViewModel(withTag(memoryTag))).toThrow(TypeError);
  });
});
