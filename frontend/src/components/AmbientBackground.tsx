/**
 * Decorative, fixed background: soft gradient orbs, an isometric line grid, and a few drifting outline
 * shapes. Pure CSS/SVG, `pointer-events-none`, and animated only via transform/opacity so it composites on
 * the GPU. Colors come from theme tokens (--orb-*, --grid-line, --shape-stroke), so it is airy in light mode
 * and atmospheric in dark mode. Disabled motion under `prefers-reduced-motion`.
 */
export function AmbientBackground() {
  return (
    <div aria-hidden className="pointer-events-none fixed inset-0 -z-10 overflow-hidden">
      {/* Gradient orbs: radial gradients instead of filter blur (much cheaper to composite). */}
      <div
        className="absolute -top-[18vh] -left-[12vw] size-[58vw] max-w-[900px] max-h-[900px] rounded-full will-change-transform motion-safe:animate-float-slow"
        style={{ background: "radial-gradient(circle at center, var(--orb-amber), transparent 68%)" }}
      />
      <div
        className="absolute top-[8vh] -right-[16vw] size-[52vw] max-w-[820px] max-h-[820px] rounded-full will-change-transform motion-safe:animate-float-slower"
        style={{ background: "radial-gradient(circle at center, var(--orb-violet), transparent 66%)" }}
      />
      <div
        className="absolute -bottom-[22vh] left-[22vw] size-[48vw] max-w-[760px] max-h-[760px] rounded-full will-change-transform motion-safe:animate-float-slow [animation-delay:-11s]"
        style={{ background: "radial-gradient(circle at center, var(--orb-cyan), transparent 66%)" }}
      />

      {/* Isometric grid, faded out toward the bottom so content areas stay clean. */}
      <svg className="absolute inset-x-0 top-0 h-[70vh] w-full [mask-image:linear-gradient(to_bottom,black,transparent)]">
        <defs>
          <pattern id="kestrel-iso" width="56" height="32" patternUnits="userSpaceOnUse">
            <path d="M0 16 L28 0 L56 16 L28 32 Z" fill="none" stroke="var(--grid-line)" strokeWidth="1" />
          </pattern>
        </defs>
        <rect width="100%" height="100%" fill="url(#kestrel-iso)" />
      </svg>

      {/* Floating outline shapes. */}
      <svg
        className="absolute top-[14vh] left-[7vw] size-28 will-change-transform motion-safe:animate-float-slower"
        viewBox="0 0 100 100"
        fill="none"
      >
        <path d="M50 4 L90 27 L90 73 L50 96 L10 73 L10 27 Z" stroke="var(--shape-stroke)" strokeWidth="1.5" />
        <path d="M50 4 L50 50 M50 50 L90 73 M50 50 L10 73" stroke="var(--shape-stroke)" strokeWidth="1" />
      </svg>
      <svg
        className="absolute top-[26vh] right-[9vw] size-20 will-change-transform motion-safe:animate-float-slow [animation-delay:-6s]"
        viewBox="0 0 100 100"
        fill="none"
      >
        <circle cx="50" cy="50" r="44" stroke="var(--shape-stroke)" strokeWidth="1.5" strokeDasharray="4 7" />
        <circle cx="50" cy="50" r="22" stroke="var(--shape-stroke)" strokeWidth="1" />
      </svg>
      <svg
        className="absolute bottom-[14vh] right-[22vw] size-14 will-change-transform motion-safe:animate-float-slower [animation-delay:-19s]"
        viewBox="0 0 100 100"
        fill="none"
      >
        <path d="M50 6 L94 50 L50 94 L6 50 Z" stroke="var(--shape-stroke)" strokeWidth="2" />
      </svg>
    </div>
  );
}
