// Candidate-side notice for the environment checks: low light and fake or
// filtered backgrounds. Fed by the server's ENV_STATUS message.
// "Got it" hides the current advice; it comes back if the advice changes OR if the
// problem went away and returned. Renders nothing when all is well.
import { useEffect, useState } from 'react'

export interface EnvStatus {
  light: 'ok' | 'dim' | 'dark'
  background: 'real' | 'blurred' | 'replaced' | 'looped' | 'unknown'
  tips: string[]
}

export default function EnvironmentBanner({ status }: { status: EnvStatus | null }) {
  const [dismissed, setDismissed] = useState('')
  const key = status ? status.tips.join('|') : ''

  // The problem is gone: forget the dismissal so the notice shows again if it returns.
  useEffect(() => {
    if (key === '') setDismissed('')
  }, [key])

  if (!status || status.tips.length === 0 || key === dismissed) return null

  const lighting = status.light !== 'ok'
  const background = status.background === 'blurred' || status.background === 'replaced' || status.background === 'looped'
  const title = lighting && background ? 'Lighting and background'
    : lighting ? (status.light === 'dark' ? 'Too dark' : 'Low light')
    : 'Background'

  return (
    <div
      role="status"
      aria-live="polite"
      className="fixed left-6 top-[124px] z-40 w-[min(calc(100vw-3rem),440px)] rounded-[14px] border border-amber-300 bg-amber-50/95 px-4 py-3 text-amber-900 shadow-lg backdrop-blur"
    >
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <p className="text-[13px] font-semibold">{title}</p>
          {status.tips.map((tip) => (
            <p key={tip} className="mt-1 text-[12.5px] leading-snug">{tip}</p>
          ))}
        </div>
        <button
          type="button"
          onClick={() => setDismissed(key)}
          className="shrink-0 rounded-full px-2 py-0.5 text-[12px] font-medium text-amber-800 hover:bg-amber-100 cursor-pointer"
          aria-label="Dismiss"
        >
          Got it
        </button>
      </div>
    </div>
  )
}
