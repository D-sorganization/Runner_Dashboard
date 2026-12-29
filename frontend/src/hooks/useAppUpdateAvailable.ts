import { useSyncExternalStore } from "react";
import { getUpdateAvailable, subscribeUpdateAvailable } from "../lib/swUpdate";

export function useAppUpdateAvailable(): boolean {
  return useSyncExternalStore(
    subscribeUpdateAvailable,
    getUpdateAvailable,
    () => false,
  );
}
