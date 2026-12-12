import { useEffect, useLayoutEffect, useRef } from "react";

export interface SpringDriver {
  /** Retarget the spring. `omega` sets the natural frequency for this flight. */
  setTarget(target: number, omega?: number): void;
  jump(value: number): void;
  read(): number;
  dispose(): void;
}

const REST = 0.0008;
const MAX_STEP = 1 / 30;

export function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

/**
 * Critically damped spring (damping ratio 1): it never overshoots and retargets
 * mid-flight, so a click during a morph reverses from the current shape instead
 * of snapping. `omega` is the natural frequency in rad/s and settles in about
 * 5.8 / omega seconds.
 */
export function createSpring(
  initial: number,
  omega: number,
  onFrame: (value: number) => void
): SpringDriver {
  let value = initial;
  let velocity = 0;
  let target = initial;
  let frequency = omega;
  let frame = 0;
  let last = 0;

  onFrame(initial);

  const tick = (now: number) => {
    const dt = Math.min(Math.max((now - last) / 1000, 0), MAX_STEP);
    last = now;
    const offset = value - target;
    const carry = velocity + frequency * offset;
    const decay = Math.exp(-frequency * dt);
    velocity = (carry - frequency * (offset + carry * dt)) * decay;
    value = target + (offset + carry * dt) * decay;
    if (Math.abs(value - target) < REST && Math.abs(velocity) < REST) {
      value = target;
      velocity = 0;
      frame = 0;
      onFrame(value);
      return;
    }
    onFrame(value);
    frame = requestAnimationFrame(tick);
  };

  const jump = (next: number) => {
    if (frame) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
    value = next;
    velocity = 0;
    target = next;
    onFrame(next);
  };

  return {
    setTarget(next, nextOmega) {
      if (nextOmega !== undefined) frequency = nextOmega;
      if (prefersReducedMotion()) {
        jump(next);
        return;
      }
      if (next === target && !frame) return;
      target = next;
      if (!frame) {
        last = performance.now();
        frame = requestAnimationFrame(tick);
      }
    },
    jump,
    read: () => value,
    dispose() {
      if (frame) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
    },
  };
}

/**
 * Keeps a spring alive for the component. The spring is created in a layout
 * effect so its first frame lands before paint, and it is the only writer of
 * the animated styles: React must not hold those properties in a style prop.
 */
export function useSpringDriver(
  initial: number,
  omega: number,
  onFrame: (value: number) => void
) {
  const driver = useRef<SpringDriver | null>(null);
  const frame = useRef(onFrame);
  const start = useRef(initial);

  useEffect(() => {
    frame.current = onFrame;
  });

  useLayoutEffect(() => {
    const spring =
      driver.current ?? createSpring(start.current, omega, (value) => frame.current(value));
    driver.current = spring;
    return () => {
      spring.dispose();
      driver.current = null;
    };
  }, [omega]);

  return driver;
}

export function clamp01(value: number): number {
  return Math.min(1, Math.max(0, value));
}
