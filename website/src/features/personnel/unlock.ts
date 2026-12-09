// The Personnel page unlock lives in lib/ (sign-out clears it); the feature re-exports it.
export { clearUnlock, getUnlock, setUnlock, unlockHeaders, useUnlock, type Unlock } from "../../lib/personnelUnlock";
