import { z } from 'zod';

/** Saved by the trusted GitHub issue search when it selects nothing. */
export const IssueSearchExplanationSchema = z.object({
  outcome: z.string(),
  headline: z.string(),
  skippedCount: z.number().int().nonnegative(),
  truncated: z.boolean(),
  issues: z.array(z.object({ issue: z.string(), category: z.string(), detail: z.string() })),
});

const ISSUE_REFERENCE = /^([\w.-]+\/[\w.-]+)#([1-9]\d*)$/;

export function IssueSearchExplanation({
  explanation,
}: {
  explanation: z.infer<typeof IssueSearchExplanationSchema>;
}) {
  return (
    <section className="stack" aria-label="Issue search explanation">
      <h4>Why no issue was selected</h4>
      <p>{explanation.headline}</p>
      {explanation.issues.length ? (
        <ul className="step-detail-list">
          {explanation.issues.map(({ issue, detail }) => {
            const reference = ISSUE_REFERENCE.exec(issue);
            return (
              <li key={issue}>
                {reference ? (
                  <a href={`https://github.com/${reference[1]}/issues/${reference[2]}`} target="_blank" rel="noreferrer">
                    {issue}
                  </a>
                ) : (
                  issue
                )}
                {': '}
                {detail}
              </li>
            );
          })}
        </ul>
      ) : null}
      {explanation.truncated ? (
        <p className="small">
          Showing {explanation.issues.length} of {explanation.skippedCount} skipped issues.
        </p>
      ) : null}
    </section>
  );
}
