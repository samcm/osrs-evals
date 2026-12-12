/**
 * The overview: its one ranked list, the page's full width. Every pairing (a model in a harness) by
 * how many evals it wins (lib/score.ts), then a cell per eval in that eval's own units, headed by its
 * sprite and name: its median amount, or on a quest its median time to finish or the stage it got to,
 * the best on each eval marked (a blank cell is an eval it didn't run); then what its runs cost;
 * fifty to a page. No score across evals: coins, levels and items don't add up. An eval only one pairing ran has no column: one cell compares nothing.
 * On a phone the eval cells sit under the pairing's name, so its evals won stay in view beside it.
 * Sorting by any column is `?sort=`, the page `?page=`; a row opens the model's page, filtered to
 * the row's level and harness, and an eval's cell that model's runs of that eval.
 */

import { useMemo, type JSX } from 'react';
import { Link, useNavigate } from '@tanstack/react-router';
import { createColumnHelper, type ColumnDef } from '@tanstack/react-table';
import clsx from 'clsx';
import { TrophyIcon } from '@heroicons/react/16/solid';
import { DataTable } from '@/components/DataTable';
import { Empty, Tip } from '@/components/bits';
import { EvalMark, VariantLabel } from '@/components/marks';
import { PageSection } from '@/components/page';
import { Popover, PopoverButton, PopoverPanel } from '@/components/Overlays/Popover';
import type { Eval } from '@/data/types';
import { evalArt, evalSlug } from '@/lib/evals';
import { compareResults, type EvalResult, type Pairing } from '@/lib/score';
import { formatClock, formatCost, formatDecimal, formatDuration, formatInt } from '@/lib/format';
import { resultValue } from '@/lib/runResult';
import { median, sum } from '@/lib/stats';
import { modelSlug } from '@/lib/series';

/** The pairing's own result on an eval, in the eval's terms: how many finished and how fast, or its median amount. */
function resultText(pairing: Pairing, e: Eval): string {
  const runs = pairing.runs.filter(r => r.eval === e.id);
  if (e.target != null) {
    const done = runs.filter(r => r.success);
    const time = median(done.map(r => r.seconds));
    return done.length
      ? `Finished ${done.length} of ${runs.length}, median ${formatDuration(time)}`
      : `Finished 0 of ${runs.length}`;
  }
  return `Median ${e.measure.toLowerCase()} ${formatInt(median(runs.map(resultValue)))}, over ${runs.length === 1 ? '1 run' : `${runs.length} runs`}`;
}

const formatPlace = (place: number | null): string =>
  place == null ? '–' : `#${Number.isInteger(place) ? formatInt(place) : formatDecimal(place)}`;

const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumSignificantDigits: 3 }).format;

/** A pairing's result on an eval as its cell shows it: an amount, a time to finish, or the stage reached. */
function cellText(r: EvalResult, e: Eval): string {
  if (e.target != null) {
    if (r.finished > 0 && r.ticks != null) return formatClock((r.ticks * e.tick_ms) / 1000);
    return `Stage ${formatInt(r.value)}`;
  }
  return r.value == null ? '–' : r.value >= 100_000 ? compact(r.value) : formatInt(r.value);
}

function HeatCell({ pairing, e, mark }: { pairing: Pairing; e: Eval; mark?: boolean }): JSX.Element | null {
  const s = pairing.evals.get(e.id);
  const won = pairing.wins.includes(e.id);
  if (!s) return mark ? null : <span className="text-xs text-muted">–</span>;
  const { variant } = pairing;
  return (
    <Tip content={`${e.title}: ${resultText(pairing, e)}`}>
      {/* The model's runs of this eval, at the row's level and harness */}
      <Link
        to="/evals/$evalId/$model"
        params={{ evalId: evalSlug(e.id), model: modelSlug(variant.model) }}
        search={{ level: [variant.thinking], harness: [variant.agent] } as never}
        onClick={ev => ev.stopPropagation()}
        className={clsx(
          'inline-flex h-6 items-center gap-1 rounded-xs px-1 text-muted tabular-nums outline-hidden transition-colors hover:bg-muted-10 hover:text-foreground focus-visible:outline-2 focus-visible:outline-primary',
          !mark && '-mr-1'
        )}
      >
        {mark && <EvalMark evalId={e.id} size={14} title="" />}
        {won && <TrophyIcon aria-label="Best on this eval" className="size-3.5 text-foreground" />}
        <span className={clsx(won && 'font-semibold text-foreground')}>{cellText(s, e)}</span>
      </Link>
    </Tip>
  );
}

/** How the leaderboard ranks, on demand: what wins each eval, then how pairings are ordered. */
function Scoring({ evals }: { evals: Eval[] }): JSX.Element {
  return (
    <Popover>
      <PopoverButton variant="soft" size="sm" nowrap>
        How it's scored
      </PopoverButton>
      <PopoverPanel
        anchor={{ to: 'bottom end', gap: 4, padding: 8 }}
        className="flex w-80 max-w-vw-less-4 flex-col gap-2 p-3 text-sm text-foreground shadow-lg"
      >
        <ul className="flex flex-col gap-1">
          {evals.map(e => (
            <li key={e.id} className="flex items-center gap-2">
              <EvalMark evalId={e.id} size={16} title={e.title} />
              <span>{evalArt(e.id).score ?? e.title}</span>
            </li>
          ))}
        </ul>
        <p>
          There's no score across evals: coins, levels and items don't add up. Each column is the eval's own result, the
          median over the pairing's runs; a quest shows its median time to finish, or the stage reached when no run
          finished. The trophy marks the best result on each eval.
        </p>
        <p>
          Pairings rank by how many evals they win, then how many they ran. Sort by any eval's column to rank on it.
        </p>
      </PopoverPanel>
    </Popover>
  );
}

type Row = Pairing & { rank: number };
const col = createColumnHelper<Row>();

export function Leaderboard({
  pairings,
  evals: every,
  sort,
  onSortChange,
  page,
  onPageChange,
}: {
  pairings: Pairing[];
  evals: Eval[];
  sort: string[];
  onSortChange: (sort: string[]) => void;
  page: number;
  onPageChange: (page: number) => void;
}): JSX.Element {
  const navigate = useNavigate();
  const rows = useMemo(() => pairings.map((p, i) => ({ ...p, rank: i + 1 })), [pairings]);
  const evals = useMemo(() => every.filter(e => pairings.filter(p => p.evals.has(e.id)).length > 1), [every, pairings]);
  const columns = useMemo(
    () =>
      [
        col.accessor('rank', {
          header: '#',
          enableSorting: false,
          meta: { className: 'w-px' },
          cell: ({ getValue }) => <span className="text-muted">{getValue()}</span>,
        }),
        col.accessor(p => p.variant.name, {
          id: 'pairing',
          header: 'Pairing',
          meta: { className: 'w-px' },
          // On a phone a long name truncates (its title has it whole) so its evals won stay in view
          cell: ({ row }) => (
            <span className="flex min-w-0 flex-col gap-1">
              <VariantLabel
                variant={row.original.variant}
                run={row.original.sample}
                compact
                className="max-md:max-w-52"
              />
              {/* A phone has no room for the eval columns: the cells under the name */}
              <span className="flex flex-wrap gap-1 md:hidden">
                {evals.map(e => (
                  <HeatCell key={e.id} pairing={row.original} e={e} mark />
                ))}
              </span>
            </span>
          ),
        }),
        col.accessor(p => p.wins.length, {
          id: 'wins',
          header: 'Evals won',
          meta: { numeric: true, className: 'w-px' },
          sortDescFirst: true,
          // The leaderboard's own order: evals won, then every eval run, then median place
          sortingFn: (a, b) =>
            a.original.wins.length - b.original.wins.length ||
            Number(a.original.complete) - Number(b.original.complete) ||
            (b.original.medianPlace ?? Infinity) - (a.original.medianPlace ?? Infinity),
          cell: ({ getValue, row }) => (
            <span className={clsx('text-base font-semibold tabular-nums', !row.original.complete && 'text-muted')}>
              {getValue() || '–'}
            </span>
          ),
        }),
        col.accessor(p => p.medianPlace, {
          id: 'place',
          header: 'Median place',
          meta: { numeric: true, className: 'w-px max-md:hidden' },
          sortUndefined: 'last',
          cell: ({ getValue }) => <span className="text-muted tabular-nums">{formatPlace(getValue())}</span>,
        }),
        ...evals.map(e =>
          col.accessor(p => p.evals.get(e.id), {
            id: `eval-${e.id}`,
            sortUndefined: 'last',
            // Better results sort first: on a quest a finish before a miss, then faster; else more
            sortingFn: (a, b) => compareResults(e, b.original.evals.get(e.id), a.original.evals.get(e.id)),
            // The eval's sprite and name, right-aligned over its numbers
            header: () => (
              <span className="inline-flex items-center gap-1.5">
                {/* The sprite where there's room for it: at 1440 the names alone fit every column */}
                <EvalMark evalId={e.id} size={16} title="" className="max-2xl:hidden" />
                {e.title}
              </span>
            ),
            meta: { numeric: true, className: 'max-md:hidden' },
            sortDescFirst: true,
            cell: ({ row }) => <HeatCell pairing={row.original} e={e} />,
          })
        ),
        // What all its runs cost together: every complete pairing ran the same evals the same number of times
        col.accessor(p => sum(p.runs.map(r => r.cost)), {
          id: 'cost',
          header: 'Spent',
          // Where every eval's column fits beside it
          meta: { numeric: true, className: 'max-md:hidden', minWidth: 1100 },
          cell: ({ getValue, row }) => (
            <span className="text-muted">
              {row.original.runs.some(r => r.cost != null) ? formatCost(getValue()) : '–'}
            </span>
          ),
        }),
      ] as ColumnDef<Row, unknown>[],
    [evals]
  );

  return (
    <PageSection title="Leaderboard" actions={<Scoring evals={every} />}>
      <DataTable
        page={page}
        pageSize={50}
        onPageChange={onPageChange}
        data={rows}
        columns={columns}
        getRowId={p => p.variant.key}
        hoverId={p => p.variant.key}
        sort={sort}
        onSortChange={onSortChange}
        onRowClick={p =>
          navigate({
            to: '/models/$model',
            params: { model: modelSlug(p.variant.model) },
            search: { level: [p.variant.thinking], harness: [p.variant.agent] } as never,
          })
        }
        empty={<Empty>No runs in this scope.</Empty>}
      />
    </PageSection>
  );
}
