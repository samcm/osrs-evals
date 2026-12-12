/**
 * The leaderboard's points: a fixed scale per eval, read from what the run did in the game, never
 * from other runs (Sam: a new model must not rebalance everyone). Each eval gives 0 to 100 points;
 * a pairing (a model at a level in a harness) scores its mean over its runs on each eval, and its
 * total is the sum over every eval, so an eval it hasn't run adds nothing.
 *
 * - Quest points: 100 × points ÷ 145, every quest point in the game.
 * - Total level: 100 × levels gained ÷ 1853, from the 28 a new character starts at to 19 skills at 99.
 * - Collection: 100 × log(1 + items) ÷ log(1 + 1000): each new kind of item is worth less than the last.
 * - Team wealth: 100 × log(1 + coins) ÷ log(1 + 10M): each tenfold is worth the same.
 * - A quest (Dragon Slayer, Hero's Quest): finishing is worth 50, and the other 50 shrink with the
 *   game time it took against the budget; a run that didn't finish gets 50 × its stage ÷ the last stage.
 * Values past a scale's end count as its end.
 */

import type { Eval, Run } from '@/data/types';
import { resultValue } from './runResult';
import { mean } from './stats';
import { variantOf, type Variant } from './series';

const clamp = (v: number): number => Math.min(100, Math.max(0, v));
const logScale = (v: number, top: number): number => (100 * Math.log1p(Math.max(0, v))) / Math.log1p(top);

/** Every quest point a character can earn in this game */
const QUEST_POINTS = 145;
/** A new character's total level, and 19 skills at 99 */
const START_LEVEL = 28;
const MAX_LEVEL = 19 * 99;

/** One run's points on its eval, 0 to 100, from its own result alone; null when it has none. */
export function runScore(e: Eval, run: Run): number | null {
  const value = resultValue(run);
  if (e.target != null) {
    if (run.success) return clamp(50 + 50 * (1 - (run.ticks ?? e.budget_ticks) / e.budget_ticks));
    return value == null ? null : clamp((50 * value) / e.target);
  }
  if (value == null) return null;
  switch (e.base) {
    case 'quest_points':
      return clamp((100 * value) / QUEST_POINTS);
    case 'total_level':
      return clamp((100 * (value - START_LEVEL)) / (MAX_LEVEL - START_LEVEL));
    case 'collection':
      return clamp(logScale(value, 1000));
    case 'team_wealth':
      return clamp(logScale(value, 10_000_000));
    default:
      return null;
  }
}

interface EvalScore {
  /** The pairing's mean points on the eval, 0 to 100 */
  score: number;
  runs: number;
}

export interface Pairing {
  variant: Variant;
  /** A run of the pairing, for its labels */
  sample: Run;
  runs: Run[];
  /** By eval id; an eval the pairing didn't run is absent */
  evals: Map<string, EvalScore>;
  /** Its total points: the sum of its per-eval points */
  score: number;
  /** It ran every eval that has runs */
  complete: boolean;
}

/** Every pairing's points per eval and in total, from its own runs; most points first. */
export function blendedScores(evals: Eval[], runs: Run[]): Pairing[] {
  const byPairing = new Map<string, Run[]>();
  for (const r of runs) {
    const key = variantOf(r).key;
    byPairing.set(key, [...(byPairing.get(key) ?? []), r]);
  }
  const played = evals.filter(e => runs.some(r => r.eval === e.id));
  return [...byPairing.values()]
    .map(list => {
      const scores = new Map<string, EvalScore>();
      for (const e of played) {
        const own = list.filter(r => r.eval === e.id);
        const s = mean(own.map(r => runScore(e, r)));
        if (s != null) scores.set(e.id, { score: s, runs: own.length });
      }
      const score = [...scores.values()].reduce((a, s) => a + s.score, 0);
      const complete = played.every(e => scores.has(e.id));
      return { variant: variantOf(list[0]), sample: list[0], runs: list, evals: scores, score, complete };
    })
    .sort((a, b) => b.score - a.score || a.variant.name.localeCompare(b.variant.name));
}

/** Points as the site shows them, whole. */
export const formatScore = (score: number | null | undefined): string =>
  score == null ? '–' : String(Math.round(score));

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
 * Where a model places among the models on an eval: its best shown pairing's points there against
 * each other model's best pairing.
 */
export function modelRank(
  all: Pairing[],
  shown: Pairing[],
  e: Pick<Eval, 'id'>,
  model: string
): { rank: number; of: number } | null {
  const best = new Map<string, number>();
  for (const p of [...all.filter(q => q.variant.model !== model), ...shown]) {
    const s = p.evals.get(e.id)?.score;
    if (s != null) best.set(p.variant.model, Math.max(best.get(p.variant.model) ?? -1, s));
  }
  const own = best.get(model);
  if (own == null) return null;
  return { rank: 1 + [...best.values()].filter(s => s > own).length, of: best.size };
}
