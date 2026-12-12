/** The hero photos are imported as files: Vite copies them into the build and gives their URL. */
declare module "*.webp" {
  const url: string;
  export default url;
}
