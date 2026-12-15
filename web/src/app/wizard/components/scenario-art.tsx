import { cn } from '@/lib/utils';

/**
 * Small scene diagrams for the onboarding scenarios: who talks to the bot,
 * where, and what it reaches for. One drawing vocabulary for all of them —
 * people, the bot's speech-bubble mark, message bubbles and a badge — with a
 * single accent per scenario, so they read as a family and not as clip art.
 */

type Tone = {
  panel: string;
  /** Background of the container the scene sits on. */
  bg: string;
  accent: string;
  accentSoft: string;
  accentStroke: string;
  accentText: string;
};

// Literal class names so Tailwind keeps them.
const TONES: Record<string, Tone> = {
  'personal-agent': {
    panel: 'fill-violet-50 dark:fill-violet-500/10',
    bg: 'bg-violet-50 dark:bg-violet-500/10',
    accent: 'fill-violet-500',
    accentSoft: 'fill-violet-100 dark:fill-violet-500/25',
    accentStroke: 'stroke-violet-400',
    accentText: 'fill-violet-600 dark:fill-violet-300',
  },
  companion: {
    panel: 'fill-pink-50 dark:fill-pink-500/10',
    bg: 'bg-pink-50 dark:bg-pink-500/10',
    accent: 'fill-pink-500',
    accentSoft: 'fill-pink-100 dark:fill-pink-500/25',
    accentStroke: 'stroke-pink-400',
    accentText: 'fill-pink-600 dark:fill-pink-300',
  },
  'team-assistant': {
    panel: 'fill-sky-50 dark:fill-sky-500/10',
    bg: 'bg-sky-50 dark:bg-sky-500/10',
    accent: 'fill-sky-500',
    accentSoft: 'fill-sky-100 dark:fill-sky-500/25',
    accentStroke: 'stroke-sky-400',
    accentText: 'fill-sky-600 dark:fill-sky-300',
  },
  'customer-service': {
    panel: 'fill-emerald-50 dark:fill-emerald-500/10',
    bg: 'bg-emerald-50 dark:bg-emerald-500/10',
    accent: 'fill-emerald-500',
    accentSoft: 'fill-emerald-100 dark:fill-emerald-500/25',
    accentStroke: 'stroke-emerald-400',
    accentText: 'fill-emerald-600 dark:fill-emerald-300',
  },
  custom: {
    panel: 'fill-slate-50 dark:fill-slate-500/10',
    bg: 'bg-slate-50 dark:bg-slate-500/10',
    accent: 'fill-slate-500',
    accentSoft: 'fill-slate-100 dark:fill-slate-500/25',
    accentStroke: 'stroke-slate-400',
    accentText: 'fill-slate-600 dark:fill-slate-300',
  },
};

export function scenarioTone(id: string): Tone {
  return TONES[id] ?? TONES.custom;
}

/** Text colour matching a scenario's accent, for icons next to the art. */
export const SCENARIO_TEXT: Record<string, string> = {
  'personal-agent': 'text-violet-600 dark:text-violet-300',
  companion: 'text-pink-600 dark:text-pink-300',
  'team-assistant': 'text-sky-600 dark:text-sky-300',
  'customer-service': 'text-emerald-600 dark:text-emerald-300',
  custom: 'text-slate-600 dark:text-slate-300',
};

const LINE = 'stroke-slate-300 dark:stroke-slate-600';
const PAPER = 'fill-white dark:fill-slate-900';
const SKIN = 'fill-slate-200 dark:fill-slate-700';
const INK = 'fill-slate-300 dark:fill-slate-600';

function Person({
  x,
  y,
  s = 1,
  tone,
}: {
  x: number;
  y: number;
  s?: number;
  tone?: string;
}) {
  return (
    <g transform={`translate(${x} ${y}) scale(${s})`}>
      <circle r={13} cy={-2} className={cn(PAPER, LINE)} strokeWidth={1.2} />
      <circle r={5} cy={-6} className={tone ?? SKIN} />
      <path
        d="M-8.5 7.5a8.5 7 0 0 1 17 0"
        className={tone ?? SKIN}
        strokeWidth={0}
      />
    </g>
  );
}

/** The LangBot mark: a speech bubble with two eyes. */
function Bot({
  x,
  y,
  s = 1,
  tone,
}: {
  x: number;
  y: number;
  s?: number;
  tone: Tone;
}) {
  return (
    <g transform={`translate(${x} ${y}) scale(${s})`}>
      <path
        d="M-17 -12a8 8 0 0 1 8-8h18a8 8 0 0 1 8 8v12a8 8 0 0 1-8 8h-11l-7 6v-6a8 8 0 0 1-8-8z"
        className={tone.accent}
      />
      <circle cx={-5} cy={-6} r={2.6} className="fill-white" />
      <circle cx={5} cy={-6} r={2.6} className="fill-white" />
    </g>
  );
}

function Bubble({
  x,
  y,
  w,
  lines = 2,
  soft,
  tone,
}: {
  x: number;
  y: number;
  w: number;
  lines?: number;
  soft?: boolean;
  tone: Tone;
}) {
  const h = 8 + lines * 7;
  return (
    <g transform={`translate(${x} ${y})`}>
      <rect
        width={w}
        height={h}
        rx={7}
        className={soft ? tone.accentSoft : cn(PAPER, LINE)}
        strokeWidth={soft ? 0 : 1}
      />
      {Array.from({ length: lines }, (_, i) => (
        <rect
          key={i}
          x={7}
          y={6 + i * 7}
          width={i === lines - 1 ? (w - 14) * 0.6 : w - 14}
          height={3}
          rx={1.5}
          className={soft ? tone.accent + ' opacity-40' : INK}
        />
      ))}
    </g>
  );
}

function Badge({
  x,
  y,
  tone,
  children,
}: {
  x: number;
  y: number;
  tone: Tone;
  children: React.ReactNode;
}) {
  return (
    <g transform={`translate(${x} ${y})`}>
      <circle
        r={9}
        className={cn(PAPER, tone.accentStroke)}
        strokeWidth={1.2}
      />
      {children}
    </g>
  );
}

function Glyph({ text, tone }: { text: string; tone: Tone }) {
  return (
    <text
      textAnchor="middle"
      dominantBaseline="central"
      fontSize={10}
      fontWeight={700}
      className={tone.accentText}
    >
      {text}
    </text>
  );
}

function Lock({ tone }: { tone: Tone }) {
  return (
    <g className={tone.accentText}>
      <rect
        x={-4}
        y={-1.5}
        width={8}
        height={6}
        rx={1.4}
        fill="currentColor"
        className={tone.accentText}
      />
      <path
        d="M-2.4 -1.5v-1.8a2.4 2.4 0 0 1 4.8 0v1.8"
        fill="none"
        className={tone.accentStroke}
        strokeWidth={1.4}
      />
    </g>
  );
}

function Book({ tone }: { tone: Tone }) {
  return (
    <g>
      <path
        d="M-5 -4h4.2a1 1 0 0 1 .8.6V5a1.6 1.6 0 0 0-1.4-.8H-5z"
        className={tone.accentText}
      />
      <path
        d="M5 -4H.8a1 1 0 0 0-.8.6V5a1.6 1.6 0 0 1 1.4-.8H5z"
        className={tone.accentText}
        opacity={0.6}
      />
    </g>
  );
}

function Heart({ tone }: { tone: Tone }) {
  return (
    <path
      d="M0 4.2s-5-3-5-6.2a2.7 2.7 0 0 1 5-1.4 2.7 2.7 0 0 1 5 1.4C5 1.2 0 4.2 0 4.2z"
      className={tone.accentText}
    />
  );
}

function Sliders({ tone }: { tone: Tone }) {
  return (
    <g>
      {[-3, 0, 3].map((y, i) => (
        <g key={y}>
          <rect
            x={-4.5}
            y={y - 0.6}
            width={9}
            height={1.2}
            rx={0.6}
            className={tone.accentText}
            opacity={0.5}
          />
          <circle
            cx={[-1.8, 2, -0.4][i]}
            cy={y}
            r={1.5}
            className={tone.accentText}
          />
        </g>
      ))}
    </g>
  );
}

function Dash({ d, tone }: { d: string; tone: Tone }) {
  return (
    <path
      d={d}
      fill="none"
      className={tone.accentStroke}
      strokeWidth={1.2}
      strokeDasharray="3 3"
      strokeLinecap="round"
    />
  );
}

function PersonalScene({ tone }: { tone: Tone }) {
  return (
    <>
      <Person x={58} y={74} s={1.35} />
      <Badge x={74} y={52} tone={tone}>
        <Lock tone={tone} />
      </Badge>
      <Bubble x={88} y={40} w={70} tone={tone} />
      <Bubble x={112} y={70} w={70} soft tone={tone} />
      <Bot x={214} y={72} s={1.35} tone={tone} />
      {/* what it can reach: the workspace's settings */}
      <Dash d="M214 46 V30 H246" tone={tone} />
      <Dash d="M236 76 H252 V96" tone={tone} />
      <Badge x={254} y={30} tone={tone}>
        <Sliders tone={tone} />
      </Badge>
      <Badge x={252} y={104} tone={tone}>
        <Book tone={tone} />
      </Badge>
    </>
  );
}

function CompanionScene({ tone }: { tone: Tone }) {
  return (
    <>
      <Person x={46} y={60} />
      <Person x={70} y={92} s={0.9} />
      <Person x={36} y={104} s={0.8} />
      <Bubble x={88} y={34} w={58} lines={1} tone={tone} />
      <Bubble x={104} y={62} w={78} soft tone={tone} />
      <Bubble x={96} y={98} w={46} lines={1} tone={tone} />
      <Bot x={222} y={74} s={1.35} tone={tone} />
      <Badge x={244} y={46} tone={tone}>
        <Heart tone={tone} />
      </Badge>
      <Badge x={152} y={104} tone={tone}>
        <Glyph text="@" tone={tone} />
      </Badge>
    </>
  );
}

function TeamScene({ tone }: { tone: Tone }) {
  return (
    <>
      <rect
        x={18}
        y={26}
        width={112}
        height={92}
        rx={14}
        fill="none"
        className={tone.accentStroke}
        strokeWidth={1.2}
        strokeDasharray="4 4"
      />
      <Person x={44} y={58} s={0.9} />
      <Person x={74} y={58} s={0.9} />
      <Person x={104} y={58} s={0.9} />
      <Person x={58} y={94} s={0.9} />
      <Person x={90} y={94} s={0.9} />
      <Bubble x={140} y={36} w={48} lines={1} tone={tone} />
      <Badge x={140} y={36} tone={tone}>
        <Glyph text="@" tone={tone} />
      </Badge>
      <Bubble x={140} y={66} w={64} soft tone={tone} />
      <Bot x={232} y={64} s={1.3} tone={tone} />
      <Dash d="M232 92 V108" tone={tone} />
      <Badge x={232} y={116} tone={tone}>
        <Book tone={tone} />
      </Badge>
    </>
  );
}

function CustomerScene({ tone }: { tone: Tone }) {
  return (
    <>
      <Person x={34} y={42} s={0.85} />
      <Person x={30} y={78} s={0.85} />
      <Person x={38} y={114} s={0.85} />
      <Bubble x={54} y={30} w={34} lines={1} tone={tone} />
      <Bubble x={50} y={66} w={40} lines={1} tone={tone} />
      <Bubble x={58} y={102} w={30} lines={1} tone={tone} />
      <Dash d="M96 44 Q120 56 128 68" tone={tone} />
      <Dash d="M96 80 H126" tone={tone} />
      <Dash d="M96 112 Q120 100 128 90" tone={tone} />
      <Bot x={150} y={78} s={1.35} tone={tone} />
      <Badge x={150} y={112} tone={tone}>
        <Book tone={tone} />
      </Badge>
      {/* hands over to a person when it is out of scope */}
      <Dash d="M178 76 H214" tone={tone} />
      <path
        d="M210 72 l5 4 -5 4"
        fill="none"
        className={tone.accentStroke}
        strokeWidth={1.2}
        strokeLinecap="round"
      />
      <Person x={240} y={78} s={1.25} tone={tone.accentSoft} />
      <path
        d="M228 70a12 12 0 0 1 24 0"
        fill="none"
        className={tone.accentStroke}
        strokeWidth={2}
        strokeLinecap="round"
      />
      <rect
        x={225}
        y={68}
        width={5}
        height={8}
        rx={2}
        className={tone.accent}
      />
      <rect
        x={250}
        y={68}
        width={5}
        height={8}
        rx={2}
        className={tone.accent}
      />
    </>
  );
}

function CustomScene({ tone }: { tone: Tone }) {
  return (
    <>
      {[44, 72, 100].map((y, i) => (
        <g key={y}>
          <rect
            x={40}
            y={y - 2}
            width={120}
            height={4}
            rx={2}
            className={INK}
          />
          <circle
            cx={[70, 128, 96][i]}
            cy={y}
            r={7}
            className={cn(PAPER, tone.accentStroke)}
            strokeWidth={1.4}
          />
        </g>
      ))}
      <Bot x={222} y={74} s={1.35} tone={tone} />
    </>
  );
}

export function ScenarioArt({
  id,
  className,
}: {
  id: string;
  className?: string;
}) {
  const tone = scenarioTone(id);
  // The tint fills the container; the scene keeps its proportions inside it.
  return (
    <div
      aria-hidden
      className={cn(
        'flex items-center justify-center overflow-hidden',
        tone.bg,
        className,
      )}
    >
      <svg
        viewBox="12 16 256 112"
        role="presentation"
        className="block size-auto h-full max-w-full"
      >
        {id === 'personal-agent' ? (
          <PersonalScene tone={tone} />
        ) : id === 'companion' ? (
          <CompanionScene tone={tone} />
        ) : id === 'team-assistant' ? (
          <TeamScene tone={tone} />
        ) : id === 'customer-service' ? (
          <CustomerScene tone={tone} />
        ) : (
          <CustomScene tone={tone} />
        )}
      </svg>
    </div>
  );
}

/** The owner sends a private message from their own account. */
export function OwnerArt({ className }: { className?: string }) {
  const tone = scenarioTone('personal-agent');
  return (
    <svg
      viewBox="0 0 120 72"
      aria-hidden
      className={cn('block size-auto', className)}
    >
      <rect width={120} height={72} rx={10} className={tone.panel} />
      <Person x={26} y={38} />
      <Badge x={38} y={22} tone={tone}>
        <Lock tone={tone} />
      </Badge>
      <Dash d="M44 38 H70" tone={tone} />
      <path
        d="M66 34 l5 4 -5 4"
        fill="none"
        className={tone.accentStroke}
        strokeWidth={1.2}
        strokeLinecap="round"
      />
      <Bot x={94} y={40} tone={tone} />
    </svg>
  );
}
