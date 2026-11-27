// An unpacked extension keeps running the files it loaded; the browser never reloads it after
// its folder is rewritten (an update.sh, a plugin update). So the extension reads its own
// manifest from disk and reloads itself when the stamp there differs from the one it runs.
// A change is acted on only once two reads a check apart agree, so a folder still being
// copied is never loaded half-written.

/** What identifies a build: the stamp `bombos-memory plugin` writes, else the version. */
export function stampOf(manifest) {
  return manifest.version_name ?? manifest.version;
}

/**
 * One check. `readDisk` answers the manifest on disk, or throws while the folder is being
 * rewritten; `pending` is the differing stamp the last check saw. Answers whether to reload
 * now and the stamp to hand the next check.
 */
export async function check({ readDisk, running, pending }) {
  let disk;
  try {
    disk = stampOf(await readDisk());
  } catch {
    // Missing or half-written while a copy runs: the next check reads it whole.
    return { reload: false, pending: null };
  }
  if (disk === stampOf(running)) return { reload: false, pending: null };
  return { reload: disk === pending, pending: disk };
}
