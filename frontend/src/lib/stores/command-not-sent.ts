// MOR-5983. The keyboard dispatcher refuses a recognised radio action when the
// radio state is gone during a reconnect, before any command reaches the
// transport. It tells the transport through this seam so the user hears the
// same single "not sent" notice. The transport installs the sink; with no
// transport installed (a test that mocks it) the call does nothing.
let sink: (() => void) | null = null;

export function setCommandNotSentSink(next: (() => void) | null): void {
  sink = next;
}

export function noteActionNotSent(): void {
  sink?.();
}
