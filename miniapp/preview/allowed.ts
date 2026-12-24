/** The preview runs only on the dev server and only when it is asked for by name. */
export function previewAllowed(env: { DEV: boolean; VITE_LOCAL_PREVIEW?: string }): boolean {
  return env.DEV === true && env.VITE_LOCAL_PREVIEW === "true";
}
