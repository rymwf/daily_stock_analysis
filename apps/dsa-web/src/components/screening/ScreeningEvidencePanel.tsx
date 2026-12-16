import type { ScreeningScreenResponse } from '../../api/screening';
import type { UiLanguage } from '../../i18n/uiText';
import { SCREENING_TEXT, screeningText } from '../../locales/screening';

const pct = (value?: number | null) => value == null ? '—' : `${value.toFixed(2)}%`;

export function ScreeningEvidencePanel({ result, language }: { result: ScreeningScreenResponse; language: UiLanguage }) {
  const copy = SCREENING_TEXT[language];
  const meta = result.snapshotMeta;
  const exposure = meta?.industryExposure;
  const evidence = result.strategyEvidence ?? [];
  if (!exposure && !evidence.length) return null;
  return (
    <div className="mt-3 grid gap-2 text-xs leading-5 text-secondary-text">
      {exposure && (
        <div className="rounded-lg bg-primary/5 px-3 py-2">
          <p className="font-medium text-foreground">
            {screeningText(language, 'industryCoverage', {
              known: exposure.known, total: exposure.total, share: pct(exposure.largestPct),
            })}
            {meta?.industryLimit ? ` · ${screeningText(language, 'industryLimit', { limit: meta.industryLimit })}` : ''}
          </p>
          <p>{Object.entries(exposure.counts).map(([name, n]) =>
            `${name === '未知' && language === 'en' ? 'Unknown' : name} × ${n}`).join(' · ')}</p>
          {exposure.known < exposure.total && <p className="font-medium text-foreground">{copy.industryUnknown}</p>}
        </div>
      )}
      {!evidence.length && <p>{copy.noEvidence}</p>}
      {evidence.map(({ mode, stage, start, end, strategyVersion, horizon, portfolio, assumptions, fillPct,
        missingSessions, inferredLimits, testReserved }) => (
        <div key={mode} className="rounded-lg border border-border px-3 py-2">
          <p className="font-medium text-foreground">
            {mode === 'replay' ? copy.evidenceReplay : copy.evidenceRecorded}
            {strategyVersion ? ` v${strategyVersion}` : ''} · {copy[stage]} · {start} – {end}
            {testReserved ? ` · ${copy.reserved}` : ''}
          </p>
          <p>{screeningText(language, 'sampleEvidence', {
            days: horizon.days, samples: horizon.samples, dates: horizon.dates,
          })}</p>
          <dl className="my-2 grid grid-cols-2 gap-2 tabular-nums sm:grid-cols-5">
            {[
              [copy.netMean, pct(horizon.meanPct)], [copy.excessMean, pct(horizon.excessPct)],
              [copy.netWin, pct(horizon.winPct)], [copy.simulated, pct(portfolio.returnPct)],
              [copy.drawdown, pct(portfolio.maxDrawdownPct)],
            ].map(([label, value]) => (
              <div key={label}><dt>{label}</dt><dd className="text-sm font-medium text-foreground">{value}</dd></div>
            ))}
          </dl>
          <p>{horizon.ci95Pct ? `${copy.interval} ${horizon.ci95Pct.map(pct).join(' – ')}` : copy.insufficient}</p>
          <p>{screeningText(language, 'evidenceCosts', {
            fill: pct(fillPct), coverage: pct(horizon.coveragePct), fees: assumptions.costBps,
            slip: assumptions.slippageBps, weight: pct(assumptions.industryWeight * 100),
          })}</p>
          <p>{[
            portfolio.status === 'marked' && copy.marked,
            portfolio.status === 'missing_path' && copy.pathMissing,
            missingSessions > 0 && screeningText(language, 'evidenceGap', { count: missingSessions }),
            inferredLimits && copy.inferredLimits,
          ].filter(Boolean).join(' · ')}</p>
        </div>
      ))}
    </div>
  );
}
