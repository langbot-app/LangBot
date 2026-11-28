export type HandoffOpener = {
  desktop: boolean;
  openExternal(url: string): Promise<void>;
  openWindow(url: string): void;
};

/** Open authorization in the system browser on desktop, otherwise use a web tab. */
export async function openHandoffUrl(url: string, opener: HandoffOpener): Promise<void> {
  if (opener.desktop) {
    try {
      await opener.openExternal(url);
      return;
    } catch {
      // Preserve the authorization path if the native opener is unavailable.
    }
  }
  opener.openWindow(url);
}
