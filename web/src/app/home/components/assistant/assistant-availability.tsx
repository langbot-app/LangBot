import { createContext, useContext, useState, type ReactNode } from 'react';

// Share the panel's existing model check. Page actions never issue their own
// provider requests, and stay out of the way until a usable model is known.
const Availability = createContext(false);
const Publish = createContext<(ready: boolean) => void>(() => undefined);

export function AssistantAvailability({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false);
  return (
    <Publish.Provider value={setReady}>
      <Availability.Provider value={ready}>{children}</Availability.Provider>
    </Publish.Provider>
  );
}

export function useAssistantReady() {
  return useContext(Availability);
}
export function useReportAssistantReady() {
  return useContext(Publish);
}
