import { setRemoteMode } from "@k3code/ink";
import { useStore } from "@nanostores/react";
import { useEffect } from "react";

import { GatewayProvider } from "./app/gatewayContext.js";
import { $uiState } from "./app/uiStore.js";
import { useMainApp } from "./app/useMainApp.js";
import { AppLayout } from "./components/appLayout.js";
import type { GatewayClient } from "./gatewayClient.js";

export function App({ gw }: { gw: GatewayClient }) {
  const {
    appActions,
    appComposer,
    appProgress,
    appStatus,
    appTranscript,
    gateway,
  } = useMainApp(gw);
  const { mouseTracking, remote } = useStore($uiState);

  // display.remote_mode arrives with the config, after Ink is already running.
  useEffect(() => {
    setRemoteMode(remote);
  }, [remote]);

  return (
    <GatewayProvider value={gateway}>
      <AppLayout
        actions={appActions}
        composer={appComposer}
        mouseTracking={mouseTracking}
        progress={appProgress}
        status={appStatus}
        transcript={appTranscript}
      />
    </GatewayProvider>
  );
}
