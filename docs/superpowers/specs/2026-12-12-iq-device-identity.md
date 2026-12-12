# IQ device identity — MOR-5509 PR2

One acquisition-owned opaque device ID joins runtime status, IQ frames and
the device picker. A sequence number orders frames; it is not device identity.

The existing `scope_source.py: IqFftSource` owns the ID for its provider.
A selected provider adopts its picker row's ID. Every native and wire frame
carries that ID; public SDR status reports it after a usable frame and a
resolved selector. The binary v2 extension uses flag `0x04`: after source ID,
one byte of device-ID length, then printable ASCII device ID, then pixels.
IQ consumers need extension support; radio/audio frames keep their layout.

`protocol.py: IqResolvedSource` follows the existing optional capability
protocols, with a typed `resolved_spec` readback for Soapy, UDP and the fake.
Soapy resolves an enumeration row before opening and pins its complete
selector for reconnects. An unresolved or ambiguous selector cannot identify
a picker row. UDP reports its configured endpoint; the fake can report a
test-supplied spec. These are provider facts, not radio-model branches.

Discovery lists candidates independently. It must not establish or replace
acquisition identity. Only a unique match against the provider's resolved
selector may receive the live producer ID in the inventory. Selection binds
the chosen row to a replacement producer, under the existing hub restart.

The browser derives the selected picker value from the last painted frame's
ID and matching status. If pixels arrive before status, paint them without a
device selection. If status arrives first, retain pixels without claiming
the new device. A delayed frame from a retired device must not relabel it.
Identity-free frames remain displayable for compatibility.

Unsupported wire message/source/flag values are ignored without clearing a
live trace. Unknown status strings are retained and rendered neutrally.
Malformed known messages retain the existing failure behavior.

The isolated Soapy discovery child enables native DEBUG logging before
loading the binding, allowing refused connections to reach the existing
reason classifier and discovery warning.

Regression coverage: filtered native refusal logging; trace visibility after
unknown wire values; both status/frame arrival orders across device switches;
bare-loopback discovery with two devices and reconnect to a pinned selector.
Validation runs only on the mini: relevant Python suites on 3.11 and 3.13,
plus frontend Vitest. No hardware or native-driver validation is implied.
