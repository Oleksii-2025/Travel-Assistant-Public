import { useState } from "react";

import flightTall480 from "../assets/photos/hero-flight-tall-480.webp";
import flightTall768 from "../assets/photos/hero-flight-tall-768.webp";
import flightWide960 from "../assets/photos/hero-flight-wide-960.webp";
import flightWide1248 from "../assets/photos/hero-flight-wide-1248.webp";
import trainTall480 from "../assets/photos/hero-train-tall-480.webp";
import trainTall768 from "../assets/photos/hero-train-tall-768.webp";
import trainWide960 from "../assets/photos/hero-train-wide-960.webp";
import trainWide1248 from "../assets/photos/hero-train-wide-1248.webp";

/** Which photo: the aircraft over a lake (flights) or the train on the viaduct (trains). */
export type PhotoVariant = "flights" | "trains";

/**
 * The tablet range gets the full 3:2 frame; phones and the desktop photo panel get the
 * 12:13 crop around the subject (as in the approved Realistic Swiss design).
 */
export const WIDE_PHOTO_MEDIA = "(min-width: 600px) and (max-width: 1023.98px)";

const TALL_SIZES = "(min-width: 1024px) 600px, 100vw";

const PHOTOS: Record<PhotoVariant, { tall: string; tallSrcSet: string; wideSrcSet: string }> = {
  flights: {
    tall: flightTall768,
    tallSrcSet: `${flightTall480} 480w, ${flightTall768} 768w`,
    wideSrcSet: `${flightWide960} 960w, ${flightWide1248} 1248w`,
  },
  trains: {
    tall: trainTall768,
    tallSrcSet: `${trainTall480} 480w, ${trainTall768} 768w`,
    wideSrcSet: `${trainWide960} 960w, ${trainWide1248} 1248w`,
  },
};

function Photo({ variant, onLoad }: { variant: PhotoVariant; onLoad?: () => void }) {
  // The flights photo is the first thing on screen; the train photo waits its turn.
  const photo = PHOTOS[variant];
  return (
    <picture className={`photo-hero__photo photo-hero__photo--${variant}`}>
      <source media={WIDE_PHOTO_MEDIA} srcSet={photo.wideSrcSet} sizes="100vw" />
      <img
        src={photo.tall}
        srcSet={photo.tallSrcSet}
        sizes={TALL_SIZES}
        width={768}
        height={832}
        alt=""
        decoding="async"
        fetchPriority={variant === "flights" ? "high" : "auto"}
        onLoad={onLoad}
        onError={onLoad}
      />
    </picture>
  );
}

/**
 * The photo behind the top of the screen: decorative only, hidden from
 * assistive technology, never catching clicks. Only the photo of the current tab is
 * shown. The train photo is requested the first time the Trains tab opens (never while
 * the train search is switched off); until it has loaded the flights photo stays.
 */
export function PhotoHero({ variant }: { variant: PhotoVariant }) {
  const [trainsRequested, setTrainsRequested] = useState(variant === "trains");
  const [trainsReady, setTrainsReady] = useState(false);
  if (variant === "trains" && !trainsRequested) setTrainsRequested(true);
  const shown: PhotoVariant = variant === "trains" && trainsReady ? "trains" : "flights";
  return (
    <div className={`photo-hero photo-hero--${variant} photo-hero--show-${shown}`} aria-hidden="true">
      <Photo variant="flights" />
      {trainsRequested ? <Photo variant="trains" onLoad={() => setTrainsReady(true)} /> : null}
      <div className="photo-hero__shade" />
    </div>
  );
}
