// MOR-2792: server RX capture is bit-exact digital silence.
// Own module so existing connection-store test mocks stay untouched.
let rxSilent = $state(false);

export function setRxSilent(v: boolean): void {
  rxSilent = v;
}

export function isRxSilent(): boolean {
  return rxSilent;
}

// MOR-6056: the last `state` the audio_session event reported. Link-bound
// like rxSilent — ws-client resets it to null when the control connection
// drops or the provider (radio) changes, and re-stamps it from the event the
// server sends on connect.
let audioSessionState = $state<string | null>(null);

export function setAudioSessionState(state: string | null): void {
  audioSessionState = state;
}

/** Receive audio is being restored; an unknown or missing state is "no". */
export function isRxRestoring(): boolean {
  return audioSessionState === 'recovering';
}
