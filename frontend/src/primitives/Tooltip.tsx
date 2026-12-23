/**
 * Tooltip primitive — accessible hover/focus tooltip (issue #801, part of #796).
 *
 * Wraps a single interactive child and shows a short description on hover OR
 * keyboard focus (accessibility parity), after a small delay. With `pinOnTap`,
 * a tap/click pins it open so touch users (who never hover, and whose tap
 * blurs) can read it; a second tap, an outside tap, or Escape dismisses it.
 * The tooltip is associated with the trigger via `aria-describedby` so screen readers announce
 * it. It dismisses on mouseleave, blur, or Escape.
 *
 * Composition contract (LoD): the child keeps its own props and event handlers
 * — Tooltip chains onto them rather than replacing them. A blank `content`
 * renders no tooltip (so callers can pass through a possibly-empty description
 * without guarding).
 *
 * Reusable: this is the single tooltip used by every nav item and action
 * button across the shell (DRY — see #802's a11y audit).
 */
import React, {
  cloneElement,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type ReactElement,
} from "react";

export type TooltipPlacement = "top" | "bottom" | "left" | "right";

export interface TooltipProps {
  /** The text shown in the tooltip. Blank → no tooltip is rendered. */
  content: string;
  /** Hover/focus open delay in milliseconds (default 250). */
  delayMs?: number;
  /** Preferred placement relative to the trigger (default "top"). */
  placement?: TooltipPlacement;
  /**
   * Tap/click pins the tooltip open until it is dismissed (touch parity).
   * Opt-in, for read-only values: action buttons must not leave their label
   * stuck open after a mouse click. Default false.
   */
  pinOnTap?: boolean;
  /**
   * "end" right-aligns a top/bottom tooltip with its trigger, for triggers at
   * the right edge of the viewport. Default "center".
   */
  align?: "center" | "end";
  /** Exactly one interactive element to attach the tooltip to. */
  children: ReactElement;
}

interface TriggerLikeProps {
  onClick?: (e: React.MouseEvent) => void;
  onMouseEnter?: (e: React.MouseEvent) => void;
  onMouseLeave?: (e: React.MouseEvent) => void;
  onFocus?: (e: React.FocusEvent) => void;
  onBlur?: (e: React.FocusEvent) => void;
  onKeyDown?: (e: React.KeyboardEvent) => void;
  "aria-describedby"?: string;
}

function placementStyle(
  placement: TooltipPlacement,
  align: "center" | "end",
): React.CSSProperties {
  const inline: React.CSSProperties =
    align === "end" ? { right: 0 } : { left: "50%", transform: "translateX(-50%)" };
  switch (placement) {
    case "bottom":
      return { top: "calc(100% + 6px)", ...inline };
    case "left":
      return { right: "calc(100% + 6px)", top: "50%", transform: "translateY(-50%)" };
    case "right":
      return { left: "calc(100% + 6px)", top: "50%", transform: "translateY(-50%)" };
    case "top":
    default:
      return { bottom: "calc(100% + 6px)", ...inline };
  }
}

export function Tooltip({
  content,
  delayMs = 250,
  placement = "top",
  pinOnTap = false,
  align = "center",
  children,
}: TooltipProps): ReactElement {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [pinned, setPinned] = useState(false);
  const rootRef = useRef<HTMLSpanElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const hasContent = content.trim().length > 0;

  const clearTimer = useCallback(() => {
    if (timer.current) {
      clearTimeout(timer.current);
      timer.current = null;
    }
  }, []);

  const show = useCallback(() => {
    if (!hasContent) return;
    clearTimer();
    if (delayMs <= 0) {
      setOpen(true);
      return;
    }
    timer.current = setTimeout(() => setOpen(true), delayMs);
  }, [hasContent, delayMs, clearTimer]);

  /** Unpin and hide (Escape, outside tap, explicit dismiss). */
  const hide = useCallback(() => {
    clearTimer();
    setOpen(false);
    setPinned(false);
  }, [clearTimer]);

  /** Hide only transient opens: a pinned tooltip survives blur/mouseleave. */
  const hideTransient = useCallback(() => {
    if (pinned) return;
    clearTimer();
    setOpen(false);
  }, [pinned, clearTimer]);

  useEffect(() => clearTimer, [clearTimer]);

  // A pinned tooltip dismisses on an outside tap, or on Escape wherever focus is.
  useEffect(() => {
    if (!pinned) return;
    const handleOutsidePointerDown = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) hide();
    };
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") hide();
    };
    document.addEventListener("pointerdown", handleOutsidePointerDown);
    document.addEventListener("keydown", handleEscape);
    return () => {
      document.removeEventListener("pointerdown", handleOutsidePointerDown);
      document.removeEventListener("keydown", handleEscape);
    };
  }, [pinned, hide]);

  const childProps = children.props as TriggerLikeProps;

  const handleClick = useCallback(
    (e: React.MouseEvent) => {
      childProps.onClick?.(e);
      if (!pinOnTap || !hasContent) return;
      clearTimer();
      if (pinned) {
        setOpen(false);
        setPinned(false);
      } else {
        setOpen(true);
        setPinned(true);
      }
    },
    [childProps, pinOnTap, hasContent, pinned, clearTimer],
  );
  const handleMouseEnter = useCallback(
    (e: React.MouseEvent) => {
      childProps.onMouseEnter?.(e);
      show();
    },
    [childProps, show],
  );
  const handleMouseLeave = useCallback(
    (e: React.MouseEvent) => {
      childProps.onMouseLeave?.(e);
      hideTransient();
    },
    [childProps, hideTransient],
  );
  const handleFocus = useCallback(
    (e: React.FocusEvent) => {
      childProps.onFocus?.(e);
      show();
    },
    [childProps, show],
  );
  const handleBlur = useCallback(
    (e: React.FocusEvent) => {
      childProps.onBlur?.(e);
      hideTransient();
    },
    [childProps, hideTransient],
  );
  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      childProps.onKeyDown?.(e);
      if (e.key === "Escape") hide();
    },
    [childProps, hide],
  );

  const describedBy = open && hasContent ? id : childProps["aria-describedby"];

  const trigger = cloneElement(children, {
    onClick: handleClick,
    onMouseEnter: handleMouseEnter,
    onMouseLeave: handleMouseLeave,
    onFocus: handleFocus,
    onBlur: handleBlur,
    onKeyDown: handleKeyDown,
    "aria-describedby": describedBy,
  } as TriggerLikeProps);

  return (
    <span ref={rootRef} style={{ position: "relative", display: "inline-flex" }}>
      {trigger}
      {open && hasContent && (
        <span
          role="tooltip"
          id={id}
          className="tooltip"
          style={{
            position: "absolute",
            zIndex: 10000,
            ...placementStyle(placement, align),
            background: "var(--tip-bg, var(--bg-tertiary))",
            color: "var(--text-primary)",
            border: "1px solid var(--border)",
            borderRadius: "var(--radius-sm, 6px)",
            padding: "4px 8px",
            fontSize: 12,
            lineHeight: 1.4,
            whiteSpace: "normal",
            maxWidth: 240,
            width: "max-content",
            boxShadow: "var(--shadow-card)",
            pointerEvents: "none",
            animation: "tooltip-fade 120ms ease-out",
            transition: "opacity 120ms ease-out",
          }}
        >
          {content}
        </span>
      )}
    </span>
  );
}
