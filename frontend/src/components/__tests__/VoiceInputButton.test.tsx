import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { fireEvent, render } from '@testing-library/react';
import { VoiceInputButton } from '../VoiceInputButton';

// ---------------------------------------------------------------------------
// Minimal SpeechRecognition mock — every constructed instance is recorded so
// tests can assert stop() on the exact instance a given effect run created.
// ---------------------------------------------------------------------------

class MockRecognition {
  continuous = false;
  interimResults = false;
  lang = 'en-US';
  onresult: ((event: SpeechRecognitionEvent) => void) | null = null;
  onerror: ((event: SpeechRecognitionErrorEvent) => void) | null = null;
  onend: (() => void) | null = null;
  start = vi.fn();
  stop = vi.fn();
  abort = vi.fn();
}

let instances: MockRecognition[] = [];

function installMock() {
  instances = [];
  // vi.fn() in Vitest 4+ requires a regular function or class when the mock
  // will be called with `new`.
  const Ctor = vi.fn(function (this: MockRecognition) {
    const inst = new MockRecognition();
    instances.push(inst);
    return inst;
  }) as unknown as typeof SpeechRecognition;
  Object.defineProperty(window, 'SpeechRecognition', {
    value: Ctor,
    writable: true,
    configurable: true,
  });
}

function removeMock() {
  for (const key of ['SpeechRecognition', 'webkitSpeechRecognition'] as const) {
    Object.defineProperty(window, key, {
      value: undefined,
      writable: true,
      configurable: true,
    });
  }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('VoiceInputButton — lifecycle cleanup (issue 4940)', () => {
  beforeEach(installMock);
  afterEach(removeMock);

  it('unmounting stops the recognition the effect started', () => {
    const { unmount } = render(<VoiceInputButton onTranscription={() => {}} />);
    expect(instances).toHaveLength(1);
    unmount();
    expect(instances[0].stop).toHaveBeenCalledTimes(1);
  });

  it('changing onTranscription stops the previous instance before a new one takes over', () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = render(<VoiceInputButton onTranscription={first} />);
    rerender(<VoiceInputButton onTranscription={second} />);
    expect(instances).toHaveLength(2);
    expect(instances[0].stop).toHaveBeenCalledTimes(1);
    expect(instances[1].stop).not.toHaveBeenCalled();
  });

  it('cleanup detaches handlers so a late end/error event cannot set state on an unmounted tree', () => {
    const { unmount } = render(<VoiceInputButton onTranscription={() => {}} />);
    unmount();
    const inst = instances[0];
    expect(inst.onresult).toBeNull();
    expect(inst.onerror).toBeNull();
    expect(inst.onend).toBeNull();
  });

  it('still toggles listening on the live instance after the effect ran', () => {
    // The button appears once recognition exists (ref set by the effect);
    // a rerender flushes that first, then the click path must work.
    const onTranscription = vi.fn();
    const { rerender, getByRole } = render(
      <VoiceInputButton onTranscription={onTranscription} />
    );
    rerender(<VoiceInputButton onTranscription={onTranscription} />);
    const button = getByRole('button');
    fireEvent.click(button);
    expect(instances[0].start).toHaveBeenCalledTimes(1);
    fireEvent.click(button);
    expect(instances[0].stop).toHaveBeenCalledTimes(1);
  });

  it('stop throwing on an already-ended session does not break unmount', () => {
    const { unmount } = render(<VoiceInputButton onTranscription={() => {}} />);
    instances[0].stop = vi.fn(() => {
      throw new Error('InvalidStateError');
    });
    expect(() => unmount()).not.toThrow();
  });
});
