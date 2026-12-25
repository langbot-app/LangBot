const MILESTONES = [1000, 500] as const;
type Milestone = (typeof MILESTONES)[number];

// The old 100-event prompt stored a single answer, not a milestone.
const STORAGE_KEY = 'langbot_github_star_milestone';
let lastShown = 0;

function readLastShown(): number {
  try {
    const saved = Number(window.localStorage.getItem(STORAGE_KEY));
    if (MILESTONES.some((value) => value === saved)) {
      lastShown = Math.max(lastShown, saved);
    }
  } catch {
    // Fall back to the current page if browser storage is unavailable.
  }
  return lastShown;
}

export function hasPendingMilestones(): boolean {
  return readLastShown() < MILESTONES[0];
}

/** Claim only the highest milestone reached, even after a long absence. */
export function claimStarMilestone(total: number): Milestone | undefined {
  const previous = readLastShown();
  const milestone = MILESTONES.find((n) => total >= n && n > previous);
  if (milestone) {
    lastShown = milestone;
    try {
      window.localStorage.setItem(STORAGE_KEY, String(milestone));
    } catch {
      // The in-memory value still prevents repeats within this page.
    }
  }
  return milestone;
}

export function formatStarCount(count: number): string {
  return count >= 1000 ? `${(count / 1000).toFixed(1)}k` : String(count);
}
