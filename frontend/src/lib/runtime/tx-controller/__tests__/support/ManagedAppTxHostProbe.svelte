<script module lang="ts">
  import type {
    ManagedAppTxController, ManagedAppTxHost,
  } from '$lib/runtime/tx-controller/managed-app-host';

  // Test-only holder for the one canonical host/controller pair installed by
  // this probe, mirroring TxControllerProbe's capture idiom.
  let capturedHost: ManagedAppTxHost | null = null;
  let capturedController: ManagedAppTxController | null = null;

  export function capturedTxHost(): ManagedAppTxHost | null {
    return capturedHost;
  }

  export function capturedTxController(): ManagedAppTxController | null {
    return capturedController;
  }

  export function resetCapturedTxHost(): void {
    capturedHost = null;
    capturedController = null;
  }
</script>

<script lang="ts">
  import {
    getManagedAppTxController, provideManagedAppTxHost,
  } from '$lib/runtime/tx-controller/managed-app-host';

  capturedHost = provideManagedAppTxHost({
    registerPreDisconnectBarrier: () => () => {},
    lifecycleReleaseSource: () => () => {},
  });
  capturedController = getManagedAppTxController();
</script>

<div class="managed-app-tx-host-probe"></div>
