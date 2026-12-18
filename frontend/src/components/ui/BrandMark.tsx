/** The Windrush ship in its yellow circle. Decorative: the wordmark beside it carries the name.
    The full drawing blurs below about 48px; a simplified small-size mark would replace it there. */
export default function BrandMark({ size = 32, className }: { size?: number; className?: string }) {
  return (
    // eslint-disable-next-line @next/next/no-img-element -- a fixed-size local PNG needs no optimisation
    <img src={size > 48 ? "/brand/mark-192.png" : "/brand/mark-96.png"} alt="" width={size} height={size}
      className={className} style={{ width: size, height: size, flexShrink: 0 }} />
  );
}
