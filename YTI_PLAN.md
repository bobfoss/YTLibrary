# YTI Initial Implementation Plan

Status: initial implementation completed locally, 2026-12-01. The independent
`YT Insights` plugin supplies `/insights`; core supplies generic history
snapshots, page lifecycle, and namespaced preferences. `TODO.md` remains the
canonical unfinished-work list. This document records the agreed design.

## Product Scope

YT Insights (YTI) explains the user's watching through a separate Insights
page and restrained channel-card summaries. The initial implementation uses
the history and metadata YTL already collects. It adds no YouTube requests,
account imports, upload-catalog scans, playback tracking, or AI calls.

The first version includes:

- Activity calendar with watch counts and estimated watch time.
- Week, month, year, all-time, and custom periods; channel time shares.
- Channel table with observed watch delay, progress, and repeat visits.
- Drill-down to the contributing history occurrences and excluded evidence.
- Optional channel-card summary and an accessible click-open detail popover.
- Video, Music, and combined scopes using the shared History projection.

OpenAI subscription integration, AI interpretation, recommendations, and a
combined preference score are explicitly deferred. Percentage of all channel
releases watched also waits for an upload inventory: the current library is
not a complete denominator. Nothing in v0.1 should call library coverage
channel release coverage.

## Metric Rules

### Population and time

- Consume the same normalized, one-to-one reconciled occurrence projection as
  History. Core/Music overlap counts once; distinct occurrences remain distinct.
- Compute period boundaries in the configured display timezone. Default to
  Past year; expose clearly labeled rolling Past week (7 local dates), Past
  month (30), Past year (365), All time, and an inclusive custom date range.
  Include the current local date and mark incomplete current-day buckets.
- Exact instants are grouped by their local date. Date-only occurrences retain
  their stored date and never acquire an invented clock time. Undated events
  appear in a separate All-time count, outside the calendar and dated periods.
- All-time summary can include usable undated estimates, but disclose their
  number and time separately so the dated chart plus Undated reconciles.
- Record an analysis-as-of instant. Preserve raw UTC instants and time precision.
  Do not split estimated content minutes across midnight or infer session ends.
- Date-window, content-type, and native provider choices define the population.
  A channel selection highlights/filters its contribution without changing the
  overall selected population used for channel share.

### Estimated watch time

- For each occurrence with a valid positive duration and an independently stored
  progress observation in the inclusive range 1..100, compute
  `duration_seconds * watch_progress_percent / 100`.
- Livestream progress can indicate reaching the live edge. Exclude stream visits
  from time and completion estimates unless an exact watch follows the stored
  broadcast end, or a date-only watch falls on a later local date. Keep their
  watch counts, recorded progress, and explicit exclusion reasons. Applying an
  ended stream's entire duration to a visit made while live is invalid.
- The product label is **Estimated watch time**; the method disclosure explains
  that this represents content minutes implied by saved progress, not measured
  elapsed viewing time. Seeking, playback speed, and resumed sessions can change
  the relationship. It is neither a lower bound nor an upper bound on true time.
- Do not reuse the canonical card's maximum lifetime progress for each watch.
  Do not substitute resume seconds or subtract successive percentages: these
  are not reliable watched-interval measurements.
- Existing progress zero conflates missing evidence with zero. Treat it as
  unknown for this estimate, not as zero time. Missing/invalid duration,
  out-of-range progress, and unavailable live duration have explicit exclusion
  reasons. Unknown provider-only progress is also excluded.
- Retain repeated occurrences independently. They support repeated-visit counts
  but cannot prove separate full rewatches. Two visits can represent one resumed
  session; v0.1 must disclose this possible overcount rather than invent a merge
  threshold or claim it has reconstructed sessions.
- Aggregate unrounded seconds; round only displayed values. If there are
  recorded watches but none are estimable, return null/Unknown, not 0 hours.
- Coverage is estimable occurrences divided by all occurrences in the same
  population, with both counts shown. This is event coverage, not a statistical
  confidence interval or percentage of actual viewing minutes captured.
- Expose watch count and distinct-video count alongside time. Do not extrapolate
  missing observations or assume that a history entry means a complete watch.

### Channel share

- Numerator: sum of usable occurrence estimates attributed to the channel.
- Denominator: sum of all usable occurrence estimates in the selected period
  and content scope, including unattributed-channel time.
- Show **Share of estimated time**, the numerator duration, and each channel's
  evidence coverage. If the denominator is zero, share is unknown.
- Top channels plus Other channels plus Unknown channel reconcile to the same
  total before rounding. A channel highlight must not turn its share into 100%.
- Explain that channels with poor progress coverage can be underrepresented;
  time share describes the covered observations, not proven total attention.

### Supporting channel metrics

- First-watch delay: first recorded watch across the full available history
  minus usable publication evidence, grouped by videos released in the selected
  period. A later repeat must not replace the earlier first watch. Require exact
  timestamps for hourly medians and within-24-hour rates. Show sample sizes;
  keep date-only comparisons separate and flag negative/conflicting differences.
  Until publication semantics are verified, identify the source as stored
  upload/publication metadata and treat results as provisional.
- Observed progress: average and distribution for eligible occurrences, exact
  100% share, and near-end (90..100%) share. Both percentages use only occurrences
  with known positive progress; show unknown counts alongside them. Do not
  describe an average observed endpoint as a measured fraction actually viewed.
- Repeat visits: distinct videos with at least two occurrences in the selected
  period divided by distinct videos watched in that period. Also show occurrence
  count and distinct videos. Label repeated visits rather than verified rewatches;
  period length affects this rate.
- Channel comparison defaults to a straightforward sortable table, with separate
  sorts for first-watch delay, repeat visits, and observed completion. Do not
  silently combine these into an affinity score or hard-code example channels.

## Page and Card Design

Use one plugin-owned **Insights** page in the normal YTL shell, retaining Search
as the landing view. Plugin ID/path: `data_mining` / `/insights`.
Place its link under the existing Meta group; do not create another top-level
section for a single destination. The page has Activity and Channels tabs.

Shared controls are period, content scope, and channel selection. Activity has
Watches / Estimated time modes. URL state is shareable; saved defaults use the
existing namespaced preference facilities. Browser Back and reload restore the
visible state. Changing controls retains the previous content with a busy state
until the latest response wins.

Activity uses the familiar daily heatmap, with a compact summary of the selected
period and evidence coverage. Wide yearly views use the existing week/day
orientation; narrow layouts reflow into month grids. Long all-time ranges use
monthly/yearly aggregation without fabricating missing days. Daily cells have
four meaningful states: no recorded watches, time unknown, partially covered,
and fully covered. In time mode use shading for magnitude and a secondary
pattern/marker for unknown or incomplete coverage; do not imply unrecorded
history proves no watching occurred.

Clicking a bucket shows its contributing channels and paginated occurrences,
including excluded rows and exclusion reasons. Selecting a channel displays its
contribution in the calendar while keeping the whole-period share denominator.
The channel table uses the same population, with sorting and links to the
channel-specific analysis. Watch-delay columns have their own clearly labeled
release-cohort denominator, rather than borrowing the watch-activity count.

Channel cards get one optional line in the established metadata style, such as
`Insights · 12% of estimated time · Past month`. This is an illustrative label,
not a stored fact. Its click-open popover includes time, coverage, delay sample,
repeat visits, the period, and a link to the page. Support keyboard/touch,
Escape, outside-click dismissal, and focus return. Do not rely on hover or add
a second graph to compact cards in the initial version.

## Package and Host Boundary

The plugin is named YT Insights (YTI). Its legacy development repository remains
`YT Data Mining`; Python package `yt_data_mining`;
distribution `yt-data-mining`; entry point and plugin ID `data_mining`. These
internal identities and storage names stay stable across the public rename.
The previous `/data_mining` page URL is removed; `/insights` is the sole page URL.
Use Python for normalization, calculation, and aggregation. Browser code owns
presentation and interaction only. Follow the existing plugin packaging,
configuration, licensing, migration, and editable-development conventions.

The host's bounded canonical video lookup, namespaced plugin APIs/assets, and
batched channel-card decorations remain shared services. YTI adds consumption
of history and a free-form page lifecycle alongside `history_occurrences_v1`,
which supplies history to the host, and search-oriented collection pages.

Two additive, feature-negotiated host capabilities have generic fake-plugin
tests and no YTI-specific semantics in core:

1. A bounded read-only occurrence snapshot service. Return stable occurrence
   and canonical identities, time precision, progress and observation evidence,
   effective duration with provenance, channel metadata, video type, and
   provider classification from shared History reconciliation. Include analysis
   time, completeness, provider errors, and a source revision/fingerprint.
   Export in bounded chunks from a consistent snapshot; close the SQLite read
   transaction before expensive plugin work. Enforce cancellation, a total-row
   limit, and an explicit incomplete result rather than silent truncation.
2. Generic plugin pages within the existing shell: namespaced route declaration,
   navigation placement, isolated mount/unmount lifecycle, shared preferences
   and request transport, and error/loading containment. Reuse collection
   registration/route validation where appropriate without forcing analytics
   into a search-results header or allowing host-DOM mutation.

The plugin must not open or attach the core SQLite database. Its own SQLite
store holds a rebuildable analytical cache and versioned method metadata,
published atomically after a successful local refresh. Reconcile removals only
after a complete source export; keep the previous successful cache on failure.
Changes to source metadata/progress, timezone, provider participation, or method
version invalidate affected results. Display analysis freshness. Requests and
card batches read cached aggregates instead of rescanning all history for every
card or Admin poll. Opening Insights refreshes stale local analysis at most once
per five minutes by default; its Refresh analysis button forces that local
refresh without starting other queued work. Admin and Update use the common
worker lifecycle for rebuilds. Do not poll YouTube independently.

## Implementation Sequence and Acceptance

1. Implement and test the two generic host capabilities. Existing plugin
   collections/cards and the ordinary History page must behave identically with
   the new plugin absent, disabled, or failing.
2. Create the independent Python package, cache schema/migrations, occurrence
   reducer, period calculator, and local refresh worker. First deliver activity,
   estimated time, coverage, and channel shares; then supporting channel metrics.
3. Build the dedicated page and drill-down, followed by the small optional card
   summary/popover using the established batched entity-card extension.
4. Run required full checks in the affected repositories. Exercise a fresh cache
   and supported cache migrations, then restart through `scripts/service.ps1`,
   retaining queue intent and verifying live API readiness and service PID.
5. Live browser QA covers timezone boundaries, rapid-input stale-response
   rejection, URL/reload persistence, narrow layouts, keyboard/touch drill-down,
   disabled/failing plugin behavior, and Music overlap. Commit each validated
   coherent change; publishing, pushing, and GitHub repository creation are
   outside this planning milestone.

Required calculation fixtures include:

- A 10-minute watch at 100%, a 20-minute watch at 50%, and a 30-minute watch with
  unknown progress yield 20 estimated minutes with 2/3 occurrence coverage.
  If the first two belong to different channels, each contributes 50% of the
  estimated time; the unknown occurrence contributes no invented duration.
- Two stored occurrences of the same 15-minute video at 100% produce two visits
  and 30 estimated content minutes, with the documented resume ambiguity. One
  occurrence appearing through both core and Music still counts once.
- No progress yields unknown time/share; missing duration stays excluded even
  with 100% progress. A single occurrence changing 20% to 80% replaces its cache
  estimate rather than appending another watch or adding both percentages.
- DST changes, UTC/Pacific midnight crossings, date-only and undated events,
  unavailable/deleted videos, unknown channels, and active streams have explicit
  expected handling. A missing identity never causes a synthetic core row.
- A partial/failed provider snapshot preserves prior cache data with a visible
  completeness warning. A complete refresh reconciles removals atomically.
- Period totals equal bucket totals plus explicitly undated time where applicable;
  channel contributions sum to the same total before display rounding.

## Later Milestones

Collect channel upload inventories to support honest release coverage and
missed-release lists. Evaluate richer progress observation histories or playback
telemetry only after the initial estimates are useful. Consider AI analysis,
OpenAI subscription sign-in, and discovery separately after the basics work.
