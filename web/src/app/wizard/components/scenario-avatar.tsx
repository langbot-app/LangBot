import { useId } from 'react';
import { cn } from '@/lib/utils';
import { scenarioTone } from './scenario-art';

/** The same speech-bubble face in four roles. Unknown presets keep the plain mark. */
export function ScenarioAvatar({ id }: { id: string }) {
  const paint = useId();
  const face =
    'M54 58Q54 35 78 35H102Q126 35 126 58V69Q126 91 103 91H84L70 101V90Q54 87 54 69Z';
  const personal = id === 'personal-agent';
  const companion = id === 'companion';
  const team = id === 'team-assistant';
  const support = id === 'customer-service';
  const tone = scenarioTone(id);

  return (
    <span
      className={cn(
        'flex h-24 w-full items-center justify-center rounded-xl sm:h-36',
        tone.bg,
      )}
    >
      <svg
        aria-hidden="true"
        viewBox="0 0 180 130"
        className="size-auto h-full max-w-full motion-safe:transition-transform motion-safe:group-hover:-translate-y-1"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <defs>
          <linearGradient id={paint} x2="0.15" y2="1">
            <stop stopColor="white" stopOpacity=".32" />
            <stop offset=".55" stopColor="white" stopOpacity="0" />
            <stop offset="1" stopColor="#221556" stopOpacity=".13" />
          </linearGradient>
        </defs>
        <g className={tone.accent}>
          <ellipse cx="90" cy="110" rx="33" ry="4" opacity=".13" />
          <path
            d="M34 42q1 7 8 8-7 1-8 8-1-7-8-8 7-1 8-8M142 82q1 5 6 6-5 1-6 6-1-5-6-6 5-1 6-6"
            opacity=".65"
          />
          <circle cx="40" cy="83" r="3" opacity=".3" />
          <circle cx="142" cy="47" r="2.5" opacity=".4" />
        </g>
        <g transform={`rotate(${companion ? 7 : personal ? -7 : 0} 90 65)`}>
          {support && (
            <path
              d="M48 68V59a42 38 0 0 1 84 0v9"
              strokeWidth="6"
              stroke="#34435c"
              fill="none"
            />
          )}
          {companion && (
            <path
              d="M58 54Q49 11 78 40L100 40Q132 7 122 54"
              className={tone.accent}
            />
          )}
          {team && (
            <g className={tone.accent}>
              <path d="M88 39V25h4v14" />
              <circle cx="90" cy="23" r="5" />
            </g>
          )}
          <path d={face} className={tone.accent} />
          <path d={face} fill={`url(#${paint})`} />
          <path
            d="M65 48q4-6 15-6"
            fill="none"
            stroke="white"
            strokeWidth="3.5"
            opacity=".42"
          />
          {companion ? (
            <g fill="none" stroke="white" strokeWidth="4">
              <path d="M72 63q5-9 10 0M98 63q5-9 10 0" />
            </g>
          ) : (
            <g fill="white">
              <rect x="74" y="55" width="8" height="14" rx="4" />
              <rect x="98" y="55" width="8" height="14" rx="4" />
            </g>
          )}
          <path
            d="M85 71q5 6 10 0"
            fill="none"
            stroke="white"
            strokeWidth="2.6"
          />
          {personal && (
            <g transform="translate(121 38) rotate(12)">
              <path
                d="M0-18Q2-3 17 0Q2 3 0 18Q-2 3-17 0Q-2-3 0-18"
                fill="#ffc64c"
                stroke="white"
                strokeWidth="3"
              />
              <path d="M15-23q1 6 7 7-6 1-7 7-1-6-7-7 6-1 7-7" fill="#ffb22e" />
            </g>
          )}
          {companion && (
            <>
              <path
                d="M132 33c-6-3-16-9-13-16 2-5 9-5 12 0 4-7 14-5 13 3-1 6-8 11-12 13"
                fill="#ff547a"
                stroke="white"
                strokeWidth="2"
              />
              <path d="M67 70h7m32 0h7" stroke="#ffb7c9" strokeWidth="4" />
            </>
          )}
          {team &&
            [43, 137].map((x) => (
              <g key={x} transform={`translate(${x} 74)`}>
                <circle r="17" fill="white" stroke="#bae6fd" strokeWidth="2" />
                <circle cy="-4" r="5" className={tone.accent} />
                <path
                  d="M-10 8a10 7 0 0 1 20 0q-10 10-20 0"
                  className={tone.accent}
                  opacity=".65"
                />
              </g>
            ))}
          {support && (
            <g fill="#34435c">
              <rect x="43" y="56" width="15" height="24" rx="7" />
              <rect x="122" y="56" width="15" height="24" rx="7" />
              <path
                d="M131 76Q131 91 111 88"
                fill="none"
                stroke="#34435c"
                strokeWidth="4"
              />
              <rect x="101" y="84" width="15" height="8" rx="4" />
            </g>
          )}
        </g>
      </svg>
    </span>
  );
}
