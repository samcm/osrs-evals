/**
 * How the site ranks pairings (a model at a level in a harness): by each eval's own result, in the
 * eval's own units, with no score across evals. Sam: a new model must never rebalance everyone, and
 * a made-up "out of 100" (relative, or per eval) is a larp; coins, levels and items don't add up.
 *
 * - On an eval scored by how much (quest points, total level, collection, team wealth), a pairing's
 *   result is the median of its runs' values; higher is better.
 * - On an eval with a target (Dragon Slayer, Hero's Quest), a pairing's result is how many of its
 *   runs finished and their median game time; any finish beats no finish, then faster is better,
 *   and between pairings that never finished, the furthest median stage.
 * - The leaderboard's order: evals won (best result there among every pairing that ran it), then
 *   pairings that ran every eval, then median place over its evals (its place on each, 1 for the
 *   best). Every comparison is between results in the same units on the same eval.
 */

import type { Eval, Run } from '@/data/types';
import { resultValue } from './runResult';
import { median } from './stats';
import { variantOf, type Variant } from './series';

/** A pairing's result on one eval, in its own units. */
export interface EvalResult {
  runs: number;
  /** Median value over its runs: the amount, or the stage reached */
  value: number | null;
  /** Runs that reached the target, on an eval with one */
  finished: number;
  /** Median ticks to finish over the runs that finished */
  ticks: number | null;
}

export interface Pairing {
  variant: Variant;
  /** A run of the pairing, for its labels */
  sample: Run;
  runs: Run[];
  /** By eval id; an eval the pairing didn't run is absent */
  evals: Map<string, EvalResult>;
  /** Evals where its result is the best of every pairing's */
  wins: string[];
  /** Its place on each eval it ran, 1 for the best result there (ties share a place) */
  places: Map<string, number>;
  /** Its median place over the evals it ran: the order after evals won */
  medianPlace: number | null;
  /** It ran every eval that has runs */
  complete: boolean;
}

function resultOf(e: Eval, runs: Run[]): EvalResult {
  const done = runs.filter(r => e.target != null && r.success);
  return {
    runs: runs.length,
    value: median(runs.map(resultValue)),
    finished: done.length,
    ticks: median(done.map(r => r.ticks)),
  };
}

/** Negative when `a` is the better result on the eval, positive when `b` is, 0 on a tie. */
export function compareResults(e: Pick<Eval, 'target'>, a: EvalResult | undefined, b: EvalResult | undefined): number {
  if (!a || !b) return a ? -1 : b ? 1 : 0;
  if (e.target != null) {
    const done = Number(b.finished > 0) - Number(a.finished > 0);
    if (done) return done;
    if (a.finished > 0) return (a.ticks ?? Infinity) - (b.ticks ?? Infinity);
  }
  return (b.value ?? -Infinity) - (a.value ?? -Infinity);
}

/** Every pairing's result on each eval, and the evals it wins; most wins first. */
export function rankPairings(evals: Eval[], runs: Run[]): Pairing[] {
  const byPairing = new Map<string, Run[]>();
  for (const r of runs) {
    const key = variantOf(r).key;
    byPairing.set(key, [...(byPairing.get(key) ?? []), r]);
  }
  const played = evals.filter(e => runs.some(r => r.eval === e.id));
  const pairings: Pairing[] = [...byPairing.values()].map(list => {
    const results = new Map<string, EvalResult>();
    for (const e of played) {
      const own = list.filter(r => r.eval === e.id);
      if (own.length) results.set(e.id, resultOf(e, own));
    }
    return {
      variant: variantOf(list[0]),
      sample: list[0],
      runs: list,
      evals: results,
      wins: [],
      places: new Map(),
      medianPlace: null,
      complete: played.every(e => results.has(e.id)),
    };
  });
  for (const e of played) {
    const ran = pairings.filter(p => p.evals.has(e.id));
    for (const p of ran) {
      const place = 1 + ran.filter(q => compareResults(e, q.evals.get(e.id), p.evals.get(e.id)) < 0).length;
      p.places.set(e.id, place);
      if (place === 1 && ran.length > 1) p.wins.push(e.id);
    }
  }
  for (const p of pairings) p.medianPlace = median([...p.places.values()]);
  return pairings.sort(
    (a, b) =>
      b.wins.length - a.wins.length ||
      Number(b.complete) - Number(a.complete) ||
      (a.medianPlace ?? Infinity) - (b.medianPlace ?? Infinity) ||
      a.variant.name.localeCompare(b.variant.name)
  );
}

/**
 * EthIQ's "best level" cut: of each model in each harness, only the thinking level that did best.
 * `ranked` is best first; returns the variant keys to keep.
 */
export function bestLevelKeys(ranked: Pick<Variant, 'key' | 'model' | 'agent'>[]): Set<string> {
  const seen = new Set<string>();
  const keep = new Set<string>();
  for (const v of ranked) {
    const group = `${v.model}|${v.agent}`;
    if (seen.has(group)) continue;
    seen.add(group);
    keep.add(v.key);
  }
  return keep;
}

/**
 * Where a model places among the models on an eval: its best shown pairing's result there against
 * each other model's best pairing's.
 */
export function modelRank(
  all: Pairing[],
  shown: Pairing[],
  e: Pick<Eval, 'id' | 'target'>,
  model: string
): { rank: number; of: number } | null {
  const best = new Map<string, EvalResult>();
  for (const p of [...all.filter(q => q.variant.model !== model), ...shown]) {
    const r = p.evals.get(e.id);
    if (!r) continue;
    const had = best.get(p.variant.model);
    if (!had || compareResults(e, r, had) < 0) best.set(p.variant.model, r);
  }
  const own = best.get(model);
  if (!own) return null;
  return { rank: 1 + [...best.values()].filter(r => compareResults(e, r, own) < 0).length, of: best.size };
}
