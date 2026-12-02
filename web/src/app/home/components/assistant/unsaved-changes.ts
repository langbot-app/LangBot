import { useEffect } from 'react';

/** Edits that leaving the page would lose, so nothing but the user leaves it. */
const dirty = new Set<symbol>();

export function useUnsavedChanges(isDirty: boolean) {
  useEffect(() => {
    if (!isDirty) return;
    const key = Symbol();
    dirty.add(key);
    return () => {
      dirty.delete(key);
    };
  }, [isDirty]);
}

/** Forms that do not report edits: creating something, and skill files. */
const UNTRACKED = (location: Location) => {
  const params = new URLSearchParams(location.search);
  return (
    params.get('id') === 'new' ||
    params.get('action') === 'create' ||
    (location.pathname === '/home/skills' && params.has('id')) ||
    (location.pathname === '/home/add-extension' && params.has('manual'))
  );
};

export function hasUnsavedForms() {
  return dirty.size > 0;
}

export function hasUnsavedChanges() {
  return dirty.size > 0 || UNTRACKED(window.location);
}
