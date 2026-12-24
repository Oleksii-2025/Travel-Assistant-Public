/** Variables of the local preview only; the app itself (`src/`) never reads them. */
interface ImportMetaEnv {
  readonly DEV: boolean;
  /** "true" opens the local preview on the dev server; anything else keeps the real app. */
  readonly VITE_LOCAL_PREVIEW?: string;
}
