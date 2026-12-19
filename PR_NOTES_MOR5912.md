Linear: MOR-5912

## Changes

- Retry TURN ChannelBind and allocation Refresh once with a fresh nonce under a two-second budget shared by queued requests. A 437 (Allocation Mismatch) can end the session immediately. A 401 after the nonce retry reports `turn_credentials_expired`. Other terminal allocation failures report `turn_allocation_lost`.
- Close the peer through the session manager, cancel and drain queued TURN sends before locking the allocation for deletion, and share one deletion task between recovery and normal teardown. Correlated peers publish one typed `webrtc_session_ended` after teardown.
- Keep TURN reallocation, ICE-pair mutation, and relay-address changes out of this recovery path. Extend the private-field guard and cover both TURN methods with the fake PoP move.
- Ship the localized “Remote link renewed” notice text in the Core catalogs. The Core browser transport uses WebSockets. The Pro companion owns WebRTC redial through its existing loss detector and opens a fresh signaling session to request a new grant and create a new offer. Wiring the typed reasons and the delayed notice into Pro remains outside this PR.

## Deferred

- In-session relay retirement and ICE restart on TURN PoP movement.
- Keeping a relay-only trickle session alive in the ICE checking state after retiring a relay.
