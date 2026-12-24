import { compareVersions } from './version';

/**
 * The app and the server plugin are a pair. True when this app is newer than the plugin it talks to, so the
 * owner should update the plugin. A plugin that is ahead of the app is the app's own update to deal with.
 */
export function pluginBehind(appVersion: string | undefined | null, pluginVersion: string | undefined | null): boolean {
  const plain = /^\d+\.\d+\.\d+$/;
  if (!appVersion || !pluginVersion || !plain.test(appVersion) || !plain.test(pluginVersion)) return false;
  return compareVersions(appVersion, pluginVersion) > 0;
}
