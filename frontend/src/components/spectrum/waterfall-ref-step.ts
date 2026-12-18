const EVENT_NAME = 'rigplane:step-waterfall-ref';
type RefStep = -1 | 1;

export function requestWaterfallRefStep(direction: RefStep): boolean {
  return typeof window !== 'undefined' && !window.dispatchEvent(new CustomEvent<RefStep>(EVENT_NAME, {
    cancelable: true,
    detail: direction,
  }));
}

export function subscribeWaterfallRefStep(step: (direction: RefStep) => boolean): () => void {
  const listener = (event: Event) => {
    if (event.defaultPrevented || !(event instanceof CustomEvent)) return;
    const direction: unknown = event.detail;
    if ((direction === -1 || direction === 1) && step(direction)) event.preventDefault();
  };
  window.addEventListener(EVENT_NAME, listener);
  return () => window.removeEventListener(EVENT_NAME, listener);
}
