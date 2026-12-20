import React, { useEffect, useRef } from "react";
import { clamp01, FLUID_MORPH, useSpringDriver } from "../lib/motion";

interface PanelToggleIconProps {
  open: boolean;
  /** Which edge the panel lives on; the glyph mirrors for the right. */
  side: "left" | "right";
  className?: string;
}

/**
 * Animated panel toggle glyph, shared by the top-left drawer switch
 * and the top-right evidence sidebar switch (mirrored). Same drawing
 * as the lucide PanelLeft/Right Open/Close pair -- rounded rect,
 * side-pane divider, chevron -- but the divider slides, the pane
 * fills in flat, and the chevron flips point-by-point on the shared
 * FLUID_MORPH spring, so 放开/收回 reads as one continuous motion
 * instead of an icon swap. Overshoot past t=1 extrapolates the
 * geometry slightly and settles back, matching the panel morph.
 */
export const PanelToggleIcon: React.FC<PanelToggleIconProps> = ({
  open,
  side,
  className,
}) => {
  const dividerRef = useRef<SVGLineElement>(null);
  const paneRef = useRef<SVGRectElement>(null);
  const chevronRef = useRef<SVGPolylineElement>(null);
  const dir = side === "right" ? 1 : -1;

  const apply = (t: number) => {
    // Divider: pane widens as the panel opens (right: x 15 -> 13.5).
    const dividerX = 12 + dir * (3 - 1.5 * t);
    dividerRef.current?.setAttribute("x1", dividerX.toFixed(2));
    dividerRef.current?.setAttribute("x2", dividerX.toFixed(2));
    // Flat pane fill fades in; no shadow, no gradient.
    if (paneRef.current) {
      const paneX = side === "right" ? dividerX : 3;
      const paneW = side === "right" ? 21 - dividerX : dividerX - 3;
      paneRef.current.setAttribute("x", paneX.toFixed(2));
      paneRef.current.setAttribute("width", Math.max(0, paneW).toFixed(2));
      paneRef.current.setAttribute("fill-opacity", (0.22 * clamp01(t)).toFixed(3));
    }
    // Chevron flips by interpolating its three points: closed points
    // toward the panel edge (放开), open points back (收回).
    const cx = 12 - dir * 2.5;
    const reach = dir * (2.6 - 5.2 * t);
    const pts = [
      [cx - reach, 8.8],
      [cx + reach, 12],
      [cx - reach, 15.2],
    ]
      .map(([x, y]) => `${x.toFixed(2)},${y}`)
      .join(" ");
    chevronRef.current?.setAttribute("points", pts);
  };

  const driver = useSpringDriver(open ? 1 : 0, FLUID_MORPH.omegaOpen, apply);

  useEffect(() => {
    driver.current?.setTarget(
      open ? 1 : 0,
      open ? FLUID_MORPH.omegaOpen : FLUID_MORPH.omegaClose,
      FLUID_MORPH.zeta
    );
  }, [open, driver]);

  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
      data-panel-toggle-icon={side}
      data-state={open ? "open" : "closed"}
    >
      <rect x="3" y="3" width="18" height="18" rx="2" />
      <rect ref={paneRef} y="3" height="18" fill="currentColor" stroke="none" />
      <line ref={dividerRef} y1="3" y2="21" />
      <polyline ref={chevronRef} />
    </svg>
  );
};
