import { useEffect, useRef, useState } from "react";
import type { ReactElement } from "react";

/**
 * Announces a list count only when it changes (WP-12, #5256).
 *
 * Wrapping a whole list in `aria-live` re-announces every poll; this keeps the
 * live region to state/count transitions and stays out of the layout.
 */
export interface LiveCountProps {
  count: number | null;
  /** Singular noun, e.g. "failed run"; pluralised with a trailing "s". */
  noun: string;
}

export function LiveCount({ count, noun }: LiveCountProps): ReactElement {
  const [message, setMessage] = useState("");
  const previous = useRef(count);

  useEffect(() => {
    if (previous.current === count) return;
    previous.current = count;
    setMessage(count === null ? "" : `${count} ${noun}${count === 1 ? "" : "s"}`);
  }, [count, noun]);

  return (
    <span className="visually-hidden" role="status">
      {message}
    </span>
  );
}
