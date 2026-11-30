import { createContext } from 'react';

/** Where the assistant puts its button: the end of the bar at the bottom. */
export const ShellBarContext = createContext<HTMLElement | null>(null);
