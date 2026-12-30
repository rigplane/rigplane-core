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

// MOR-1822: the first RX frame of the CURRENT LIVE request has arrived.
// `audioConnected` alone cannot tell "never was live" from "was live, went
// down": on the first press of LIVE the socket is not open yet, and a reader
// of that alone narrates a stream that never existed as lost. Reset by every
// new request (AudioManager.startRx) and never by a socket drop — after the
// first frame a drop is a loss, before it the channel is still connecting.
// Lives here, not beside `audioConnected`, for this module's own reason
// above: the connection-store test doubles stay untouched.
let rxAudioStreaming = $state(false);

export function setRxAudioStreaming(v: boolean): void {
  rxAudioStreaming = v;
}

export function isRxAudioStreaming(): boolean {
  return rxAudioStreaming;
}
