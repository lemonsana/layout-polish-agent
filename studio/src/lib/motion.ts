import { useEffect, useLayoutEffect, useRef } from "react";

export interface SpringDriver {
  /**
   * Retarget the spring. `omega` sets the natural frequency for this
   * flight; `zeta` is the damping ratio (1 = critically damped, below
   * 1 overshoots and settles back, which reads as fluid damping).
   */
  setTarget(target: number, omega?: number, zeta?: number): void;
  jump(value: number): void;
  read(): number;
  dispose(): void;
}

/**
 * The one fluid-morph spring (user-tuned 2026-12-13 on the system
 * panel): zeta 0.72 overshoots the target size by about 4% and settles
 * back; open settles in about 0.65s, close about 0.58s. Every
 * button-to-panel morph (system panel, evidence sidebar) uses these
 * exact parameters -- do not fork a second curve.
 */
export const FLUID_MORPH = { omegaOpen: 11.2, omegaClose: 12.8, zeta: 0.72 } as const;

/**
 * Sign-preserving shaping for morph mappings: the underdamped spring
 * overshoots past 1 on open and below 0 on close, and size/radius must
 * follow it there and settle back instead of clamping flat.
 */
export function morphShape(t: number, power: number): number {
  return Math.sign(t) * Math.pow(Math.abs(t), power);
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
 * Damped spring, critically damped by default (zeta 1, no overshoot).
 * It retargets mid-flight, so a click during a morph reverses from the
 * current shape instead of snapping. `omega` is the natural frequency
 * in rad/s; a critically damped flight settles in about 5.8 / omega
 * seconds, an underdamped one (zeta < 1) overshoots by
 * exp(-pi*zeta/sqrt(1-zeta^2)) and settles in about 4.6/(zeta*omega).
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
  let damping = 1;
  let frame = 0;
  let last = 0;

  onFrame(initial);

  const tick = (now: number) => {
    const dt = Math.min(Math.max((now - last) / 1000, 0), MAX_STEP);
    last = now;
    const offset = value - target;
    if (damping < 1) {
      // Analytic underdamped step: exact for any dt, keeps velocity
      // continuous when retargeted mid-flight.
      const a = damping * frequency;
      const wd = frequency * Math.sqrt(1 - damping * damping);
      const decay = Math.exp(-a * dt);
      const cos = Math.cos(wd * dt);
      const sin = Math.sin(wd * dt);
      const b = (velocity + a * offset) / wd;
      value = target + decay * (offset * cos + b * sin);
      velocity = decay * (velocity * cos - (a * b + offset * wd) * sin);
    } else {
      const carry = velocity + frequency * offset;
      const decay = Math.exp(-frequency * dt);
      velocity = (carry - frequency * (offset + carry * dt)) * decay;
      value = target + (offset + carry * dt) * decay;
    }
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
    setTarget(next, nextOmega, nextZeta) {
      if (nextOmega !== undefined) frequency = nextOmega;
      if (nextZeta !== undefined) damping = nextZeta;
      // No prefers-reduced-motion jump: in WebView2 that media query
      // follows the Windows accessibility animation setting, which
      // silently turned every Studio spring (system morph, sidebar)
      // into an instant snap on machines with it off. Studio's morphs
      // are short, user-triggered and spatial; they always animate.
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
