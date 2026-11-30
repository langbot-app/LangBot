import { createContext } from 'react';

/** Where the assistant puts its button: the end of the bar at the bottom. */
export const ShellBarContext = createContext<HTMLElement | null>(null);

/** Where a page that needs all the room puts its own controls: the top bar. */
export const PageHeaderContext = createContext<HTMLElement | null>(null);
