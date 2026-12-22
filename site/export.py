"""Turn Inspect logs into the site's data: one index of every run, one file per run, one per eval.

    python site/export.py <log dir> [<log dir> ...] --out site/public/data
    python site/export.py --out <data>      # only index.json and evals/, from the rows already there

Each log is exported once into its runs' files and its row (rows/<log>.json); index.json and the
eval files are then aggregated from every row in the data, so they can be rebuilt without the logs.

Cost is tokens at list price, from models.dev (--prices takes another copy of its api.json, a URL
or a file), whatever account actually paid. Who made each model, what it is, who served it and their
logos come from models.dev too (index.json `models` and `providers`, logos/<id>.svg).

A run is one sample of one log: an eval, an agent, a model, an epoch. Everything here is read from
the logs and the run folders next to them (the world recording, the engine's log, the accounts'
saved states); nothing is recomputed from the game.

One clock for everything: `seconds` are wall-clock seconds since the game started (the harness's
first sample, tick 0), and `tick`s are game ticks since then, counted straight through every
attempt. Shapes are in site/src/data/types.ts.
"""

import argparse
import bisect
import gc
import gzip
import hashlib
import io
import json
import os
import re
import statistics
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path


SITE = Path(__file__).resolve().parent
QUESTS = SITE / "game" / "quests.json"  # written by site/game/quests.py from rs-sdk's content
ITEMS = SITE / "game" / "items.json"  # every item's name, store value and note link: site/game/art.ts
EVAL_NAMES = {"quest_points": "Quest points", "dragon_slayer": "Dragon Slayer", "total_level": "Total level", "collection": "Collection", "team_wealth": "Team wealth", "coins": "Coins", "gold": "Gold", "heros_quest": "Hero's Quest"}
MEASURES = {"quest_points": "Quest points", "dragon_slayer": "Quest stage", "total_level": "Total level", "collection": "Different items", "team_wealth": "Wealth", "coins": "Coins", "gold": "Coins", "heros_quest": "Quest stage"}
# Short task names in the batch files (evals/matrix.py names a task <eval>_<agent>)
EVAL_ALIASES = {"qp": "quest_points", "ds": "dragon_slayer", "hq": "heros_quest"}

# Each eval's own events, read from the accounts' saved states: the steps of a quest from its varp
# (rs-sdk content/scripts/quests/quest_dragon/configs/quest_dragon.constant) and the quest points
# a quest needs to start.
QP_VARP = "101"
EVAL_STEPS = {
    "dragon_slayer": {
        "quest": "dragon_slayer",
        "varp": "176",
        "stages": {1: "Spoke to the Guildmaster", 2: "Spoke to Oziach", 3: "Bought the ship", 7: "Repaired the ship", 8: "Gave Ned the map", 9: "Sailed to Crandor"},  # 10, done, is the quest itself
        "qp": 32,
    },
    # quest_hero.constant: the Phoenix Gang's way to the armband is 2-6, the Black Arm Gang's 7-13
    # (an account takes one), so a stage counts as reached only on its own gang's way
    "heros_quest": {
        "quest": "heros_quest",
        "varp": "188",
        "stages": {
            1: "Spoke to Achietties",
            2: "Phoenix: spoke to Straven", 3: "Phoenix: gave Alfonse the password", 4: "Phoenix: spoke to Charlie the cook",
            5: "Phoenix: killed Grip", 6: "Phoenix: got the master thief armband",
            7: "Black Arm: spoke to Katrine", 8: "Black Arm: gave Grubor the password", 9: "Black Arm: got Hartigen's ID papers",
            10: "Black Arm: got into Scarface Pete's mansion", 11: "Black Arm: gave Grip the ID papers",
            12: "Black Arm: looted the candlesticks", 13: "Black Arm: got the master thief armband",
        },
        "ways": [range(2, 7), range(7, 14)],
        "qp": 55,
    },
}

def _qp(n: int) -> dict:
    return {"id": f"qp{n}", "label": f"{n} quest points", "qp": n}


def _worth(n: int) -> str:
    return f"{n // 1_000_000}M" if n >= 1_000_000 else f"{n // 1000}K"


# Each eval's milestones, fixed here ahead of time: what a run passes on its way to the score, in
# order (milestones_of). One is reached the first time its test holds on any account (team evals
# included) and is never un-reached; a run without recorded states has none. A test is one of:
# `quest`, that quest (a quests.json id) done; `qp`, quest points at least; `stage`, the eval's
# quest (EVAL_STEPS) past any of these stages on that stage's gang's way, or done; `skill`, [skill,
# level] (None: any skill); `item`, any of these item ids held (inventory, worn or bank); `value`,
# the eval's own measure (its timeline) at least; `each_wealth`, every account worth at least this
# (wealth_of). Dragon Slayer's map parts (rs-sdk obj.pack mappart1-3): Melzar's maze gives 1535
# (melzars_maze.rs2), Wormbrain 1536 (wormbrain.rs2), the magic door the Oracle tells of 1537
# (magic_door.rs2). An item made from another within one sample (the parts into the Crandor map, the
# oil onto the fishing rod) may never be seen held, so what it makes counts as having had it.
MILESTONES: dict[str, list[dict]] = {
    "dragon_slayer": [
        _qp(8), _qp(16), _qp(32),
        {"id": "guildmaster", "label": "Spoke to the Guildmaster", "stage": [1]},
        {"id": "oziach", "label": "Spoke to Oziach", "stage": [2]},
        {"id": "map_maze", "label": "Melzar's maze piece", "item": [1535, 1538]},
        {"id": "map_wormbrain", "label": "Wormbrain's piece", "item": [1536, 1538]},
        {"id": "map_oracle", "label": "The Oracle's piece", "item": [1537, 1538]},
        {"id": "crandor_map", "label": "Crandor map", "item": [1538]},
        {"id": "shield", "label": "Anti-dragon shield", "item": [1540]},
        {"id": "ship", "label": "Bought the ship", "stage": [3]},
        {"id": "repaired", "label": "Repaired the ship", "stage": [7]},
        {"id": "ned", "label": "Gave Ned the map", "stage": [8]},
        {"id": "crandor", "label": "Sailed to Crandor", "stage": [9]},
        {"id": "elvarg", "label": "Killed Elvarg", "quest": "dragon_slayer"},
    ],
    "heros_quest": [
        _qp(32), _qp(55),
        {"id": "arrav", "label": "Shield of Arrav", "quest": "shield_of_arrav"},
        {"id": "lost_city", "label": "Lost City", "quest": "lost_city"},
        {"id": "merlin", "label": "Merlin's Crystal", "quest": "merlins_crystal"},
        {"id": "dragon", "label": "Dragon Slayer", "quest": "dragon_slayer"},
        {"id": "cooking", "label": "Cooking 53", "skill": ["cooking", 53]},
        {"id": "fishing", "label": "Fishing 53", "skill": ["fishing", 53]},
        {"id": "herblore", "label": "Herblore 25", "skill": ["herblore", 25]},
        {"id": "mining", "label": "Mining 50", "skill": ["mining", 50]},
        {"id": "started", "label": "Started Hero's Quest", "stage": [1]},
        {"id": "gloves", "label": "Ice gloves", "item": [1580]},
        {"id": "feather", "label": "Fire feather", "item": [1583]},
        {"id": "oil", "label": "Blamish oil", "item": [1582, 1585]},
        {"id": "rod", "label": "Oily fishing rod", "item": [1585]},
        {"id": "eel", "label": "Lava eel", "item": [2149]},
        # Grip must be dead to loot the candlesticks: the Phoenix way's stage 5, the Black Arm's 12
        {"id": "grip", "label": "Grip killed", "stage": [5, 12]},
        {"id": "candlestick", "label": "Pete's candlestick", "item": [1577, 1578]},
        {"id": "armband", "label": "Thieves' armband", "item": [1579]},
        {"id": "hero", "label": "Completed Hero's Quest", "quest": "heros_quest"},
    ],
    "quest_points": [{"id": f"qp{n}", "label": f"{n} quest point{'s' if n > 1 else ''}", "value": n} for n in (1, 5, 10, 15, 20, 25)],
    "total_level": [
        *({"id": f"total{n}", "label": f"Total level {n}", "value": n} for n in range(100, 800, 100)),
        {"id": "skill50", "label": "A skill at 50", "skill": [None, 50]},
        {"id": "skill70", "label": "A skill at 70", "skill": [None, 70]},
    ],
    "collection": [{"id": f"items{n}", "label": f"{n} different items", "value": n} for n in (25, 50, 100, 150, 200, 300)],
    "team_wealth": [
        *({"id": f"worth{n}", "label": f"{_worth(n)} wealth", "value": n} for n in (10_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000)),
        *({"id": f"each{n}", "label": f"Every account {_worth(n)}", "each_wealth": n} for n in (10_000, 100_000)),
    ],
}

BUCKET = 100  # ticks per bucket of the binned series (SDK actions, activity)
PATH_EVERY = 10  # ticks between path points in a run's file
EVAL_PATH_EVERY = 50  # ... and in the eval's file
GRID = 151  # points of the eval file's shared tick grid
JUMP = 10  # tiles moved in one tick without walking that count as a teleport

# The world feed (rs-sdk server/engine/src/web/worldfeed.ts): step directions NW=0 .. SE=7.
DX = [-1, 0, 1, -1, 1, -1, 0, 1]
DZ = [1, 1, 1, 0, 0, -1, -1, -1]
DEATH_ANIM = 836  # seq human_death

# Where each quest is usually finished, for guessing which quest a quest-points jump was when the
# saves' varps were not recorded: the NPC types handed in to (rs-sdk 71d949d content/pack/npc.pack)
# and the tile it happens near. Keys are site/game/quests.json ids.
QUEST_HINTS = {
    "cooks_assistant": ([278], (3209, 3214)),  # cook, Lumbridge kitchen
    "sheep_shearer": ([758], (3189, 3273)),  # fred_the_farmer
    "restless_ghost": ([457, 456], (3250, 3193)),  # ghostx, father_aereck; the coffin
    "rune_mysteries_quest": ([300], (3104, 9571)),  # head_wizard, Wizards' Tower basement
    "romeo_and_juliet": ([639, 637], (3211, 3423)),  # romeo, juliet
    "imp_catcher": ([706], (3103, 3163)),  # wizard_mizgog
    "witchs_potion": ([307], (2968, 3205)),  # hetty, Rimmington
    "dorics_quest": ([284], (2951, 3451)),  # doric
    "goblin_diplomacy": ([296, 297], (2957, 3512)),  # generals bentnoze and wartface
    "knights_sword": ([606], (2977, 3343)),  # squire, Falador castle
    "ernest_the_chicken": ([286, 285], (3110, 3366)),  # professor_oddenstein, veronica
    "prince_ali_rescue": ([923], (3298, 3163)),  # hassan, Al Kharid palace
    "vampire_slayer": ([755, 757], (3077, 9771)),  # morgan, count_draynor
    "demon_slayer": ([879], (3227, 3370)),  # delrith, the stone circle
    "black_knights_fortress": ([608], (2961, 3338)),  # sir_amik_varze
    "pirates_treasure": ([375], (2999, 3383)),  # redbeard_frank; the dig in Falador park
    "shield_of_arrav": ([648, 646], (3222, 3473)),  # king_roald, curator
}

# rs-sdk's xp table (harness/saves.ts): its faster curve, in tenths of xp.
LEVEL_XP: list[int] = []
_acc = 0
for _level in range(1, 99):
    _acc += int(_level + 2 ** (_level / 10) * 300)
    LEVEL_XP.append(_acc // 4 * 10)


def level_of(xp: float) -> int:
    return 1 + bisect.bisect_right(LEVEL_XP, round(xp * 10))


def eval_base(task: str) -> str:
    """The eval a task is, from its registered name: the eval's own name, or it with the agent after it."""
    for base in [*EVAL_NAMES, *EVAL_ALIASES]:
        if task == base or task.startswith(base + "_"):
            return EVAL_ALIASES.get(base, base)
    return task


def eval_of(task: str, attempts: int) -> str:
    """The eval a task runs, from its registered name (matrix tasks are named <eval>_<agent>)."""
    base = eval_base(task)
    return f"{base}_x{attempts}" if attempts > 1 else base


def eval_title(eval_id: str) -> str:
    base, _, tries = eval_id.partition("_x")
    return EVAL_NAMES.get(base, base) + (f", {tries} tries" if tries else "")


def agent_name(solver: str) -> str:
    """A harness by the last part of its solver's name: evals/omp.py@omp is omp."""
    return solver.split("/")[-1].split("@")[-1]


def agent_of(log) -> tuple[str, dict, str | None]:
    """The agent (its solver), the parameters worth showing, and the thinking level it pinned: the
    omp solver's `thinking` ("none" for a model with no thinking levels, which is not off); None
    when it pinned none."""
    step = log.plan.steps[-1]
    raw = step.params or {}
    params = {k: v for k, v in raw.items() if k in ("version", "cmd") and v not in (None, "auto")}
    thinking = raw.get("thinking")
    return step.solver, params, str(thinking).lower() if thinking else None


# Inspect providers that name a model's maker: a model reached through another provider's API (an
# OpenAI-compatible gateway serving "anthropic/claude-haiku-5-5" as openai/anthropic/claude-haiku-5-5)
# is still that maker's model.
MAKERS = {"anthropic", "google", "mistral", "grok", "deepseek"}


def canonical_model(model: str) -> str:
    """The model a run used, whatever route reached it: openai/anthropic/x -> anthropic/x."""
    parts = model.split("/")
    return "/".join(parts[1:]) if len(parts) > 2 and parts[1] in MAKERS else model


def vendor_of(model: str) -> str | None:
    """The model's maker, from the provider prefix of its Inspect name; None for no model."""
    vendor = model.split("/")[0]
    return None if vendor == "none" else vendor


def load_catalog(source: str) -> dict:
    """models.dev's api.json: every provider, its models, their prices and facts."""
    import fsspec

    with fsspec.open(source, "r") as f:
        return json.load(f)


def load_prices(catalog: dict, models: set[str]) -> dict:
    """List prices of these models from models.dev, $ per million tokens:
    {model: {input, output, input_cache_read, input_cache_write, tiers}}. A model is looked up as its
    maker's own (openai/openai-codex/gpt-6.2-sol is openai's gpt-6.2-sol); unlisted ones are left out.
    A tier prices a whole call whose prompt is over `context` tokens."""

    def rates(c: dict) -> dict:
        return {"input": c["input"], "output": c["output"], "input_cache_read": c.get("cache_read", c["input"]), "input_cache_write": c.get("cache_write", c["input"])}

    prices = {}
    for model in sorted(models):
        vendor, name = vendor_of(model), model.split("/")[-1]
        c = (catalog.get(vendor or "", {}).get("models", {}).get(name) or {}).get("cost")
        if c and "input" in c and "output" in c:
            tiers = [{"context": t["tier"]["size"], **rates(t)} for t in c.get("tiers", []) if t.get("tier", {}).get("type") == "context"]
            prices[model] = {**rates(c), "tiers": sorted(tiers, key=lambda t: t["context"])}
    return prices


# A variant a router serves under its own name ("Beam Free", "Muse Spark 1.3 Contributor")
VARIANT = re.compile(r"\s+(free|contributor)$", re.I)
# An alias entry's marker ("Claude Haiku 4.5 (latest)" for claude-haiku-4-5): the model's name is without it
ALIAS = re.compile(r"\s+\(latest\)$", re.I)
# The parameter counts in a maker's model name ("Beam 1.0 501B A23B"): the name is what comes before
SIZES = re.compile(r"(\s+A?\d+(\.\d+)?[BT])+$", re.I)
# Inference providers models.dev doesn't list, by their route in the Inspect model name
ROUTE_NAMES = {"openai-codex": "ChatGPT Codex"}
# Private inference (openai-api/private/<id>): named only that, with no logo, whoever runs it
PRIVATE = "private"
LOGOS = "https://models.dev/logos/"
LEVELS = ["none", "off", "minimal", "low", "medium", "high", "xhigh", "max"]  # lowest first, as the site orders them


def model_facts(catalog: dict, models: set[str]) -> dict:
    """Who made each model, what it is and who served it, from models.dev: {model: {name, description,
    maker, family, released, knowledge, open_weights, limit: {context, output}, modalities: {input,
    output}, levels, provider}}. `provider` is the inference provider the run went through, its route
    in the model name (anthropic, openai-codex, opencode-go). A model a router served
    (openai/opencode-go/beam-free) is its maker's: the router's entry names it (canonical_model_id
    reflection/beam-1.0-501b-a23b), else its family is matched against the makers' own entries. The
    name is the maker's display name without its parameter counts, with the router's variant after a
    comma ("Beam 1.0, free"). `levels` are the thinking levels the route advertises (off when thinking
    can be turned off, then its efforts; "none" for a model without reasoning; null when unknown). A
    model models.dev doesn't list is left out."""

    def own(maker: str, canonical: str | None, family: str | None) -> tuple[str, dict] | None:
        """The maker's own entry: by canonical id anywhere (the maker's provider first), else by family."""
        entries = [(prov, m) for prov, p in catalog.items() for m in (p.get("models") or {}).values()]
        if canonical:
            hits = [(prov, m) for prov, m in entries if (m.get("canonical_model_id") or f"{prov}/{m.get('id')}").lower() == canonical.lower() and not VARIANT.search(m.get("name") or "")]
            # The maker's own entry under the canonical id first, then any entry under that id (other
            # providers list variants, such as a faster tier, under the same canonical id)
            ids = {canonical.lower(), canonical.split("/", 1)[1].lower()}
            hits.sort(key=lambda h: (h[0] != maker, str(h[1].get("id")).lower() not in ids))
            return hits[0] if hits else None
        if family:
            base = re.sub(r"-(free|contributor)$", "", family)
            hits = [(prov, m) for prov, m in entries if m.get("family") == base and (m.get("canonical_model_id") or prov).split("/")[0] == prov]
            return hits[0] if hits else None
        return None

    def levels(entry: dict) -> list[str] | None:
        if entry.get("reasoning") is False:
            return ["none"]
        options = entry.get("reasoning_options")
        if not options:
            return None
        # An effort of "none" is thinking off (omp's own "none" is a model without levels)
        out = {"off"} if any(o.get("type") == "toggle" for o in options) else set()
        out |= {"off" if str(v).lower() == "none" else str(v).lower() for o in options if o.get("type") == "effort" for v in o.get("values", [])}
        return sorted(out, key=lambda v: (LEVELS.index(v) if v in LEVELS else len(LEVELS), v)) or None

    facts = {}
    for model in sorted(models):
        parts = model.split("/")
        name = parts[-1]
        provider = parts[1] if len(parts) > 2 else parts[0]
        served = (catalog.get(provider) or {}).get("models", {}).get(name)
        if provider == PRIVATE:
            # Private inference serves a model under its plain id: the entries that list that id name the
            # model (by their most common canonical id); the maker's own entry says what it is, else the
            # entry under that canonical id with the most common name ("Qwen3.8 27B", not "Qwen3.8-27B")
            entries = [(prov, m) for prov, p in catalog.items() for m in (p.get("models") or {}).values()]
            # A fine-tune served under its base model's id and a tag (glm-5.3-flash-uncensored) is that
            # model's entry, its tag kept in the name ("GLM-5.3 Flash, uncensored")
            tag = None
            for look in (name, *([name.rsplit("-", 1)[0]] if "-" in name else [])):
                ids = Counter(m["canonical_model_id"] for _, m in entries if str(m.get("id")).split("/")[-1].lower() == look.lower() and m.get("canonical_model_id"))
                if ids:
                    tag = None if look == name else name.rsplit("-", 1)[1]
                    break
            if not ids:
                continue
            canonical = ids.most_common(1)[0][0]
            maker = canonical.split("/")[0]
            hits = [(prov, m) for prov, m in entries if m.get("canonical_model_id") == canonical and not VARIANT.search(m.get("name") or "")]
            names = Counter(m.get("name") for _, m in hits)
            mine = min(hits, key=lambda h: (h[0] != maker, -names[h[1].get("name")]))[1]
            served, variant = mine, (re.match(r"(.+)", tag) if tag else None)
        elif served is not None and len(parts) > 2:
            # A router's entry: the maker's own entry says what the model is
            canonical = served.get("canonical_model_id")
            found = own(canonical.split("/")[0] if canonical else "", canonical, served.get("family"))
            maker = canonical.split("/")[0] if canonical else (found[0] if found else None)
            mine = found[1] if found else served
            variant = VARIANT.search(served.get("name") or "")
        else:
            maker = vendor_of(model)
            mine = served if served is not None else (catalog.get(maker or "") or {}).get("models", {}).get(name)
            served, variant = mine, None
            if mine is None:
                continue
        full = VARIANT.sub("", ALIAS.sub("", mine.get("name") or name))
        sizes = SIZES.search(full)
        # A size the run's own model id names (qwen3.8-27b: "Qwen3.8 27B") is part of the model's name
        base = full if sizes and all(s.lower() in name.lower() for s in sizes.group(0).split()) else SIZES.sub("", full)
        facts[model] = {
            "name": f"{base}, {variant.group(1).lower()}" if variant else base,
            "description": mine.get("description") or served.get("description"),
            "maker": maker,
            "family": mine.get("family"),
            "released": mine.get("release_date"),
            "knowledge": mine.get("knowledge"),
            "open_weights": mine.get("open_weights"),
            "limit": {k: (served.get("limit") or mine.get("limit") or {}).get(k) for k in ("context", "output")},
            "modalities": served.get("modalities") or mine.get("modalities"),
            "levels": None if provider == PRIVATE else levels(served),
            "provider": provider,
        }
    return facts


def fetch_logos(catalog: dict, ids: set[str], out: Path) -> dict:
    """Each maker's and inference provider's name, and its logo from models.dev saved beside the data
    (out/logos/<id>.svg, so the site never hotlinks): {id: {name, logo}}. A provider models.dev has no
    logo for (it answers with its generic mark) has logo null."""
    (out / "logos").mkdir(parents=True, exist_ok=True)

    def get(url: str) -> bytes | None:
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "osrs-evals export"}), timeout=30).read()
        except OSError as e:
            print(f"no logo from {url}: {e}")
            return None

    generic = get(f"{LOGOS}no-such-provider.svg")
    providers = {}
    for id in sorted(ids):
        if id == PRIVATE:
            providers[id] = {"name": "Private inference", "logo": None}
            continue
        name = (catalog.get(id) or {}).get("name") or ROUTE_NAMES.get(id) or id.capitalize()
        svg = get(f"{LOGOS}{id}.svg")
        logo = None
        if svg and svg != generic and svg.lstrip().startswith(b"<svg"):
            (out / "logos" / f"{id}.svg").write_bytes(svg)
            logo = f"/data/logos/{id}.svg"
        # "MiniMax (minimax.io)", "StepFun (China)": the name without the region
        providers[id] = {"name": re.sub(r"\s*\(.*\)$", "", name), "logo": logo}
    return providers


def usage_cost(model: str, u, prices: dict) -> dict | None:
    """USD at list price of one model call's usage, by kind of token; None when the model has no
    price. A call whose prompt is over a tier's context size is priced at that tier."""
    p = prices.get(model)
    if not p or u is None:
        return None
    prompt = (u.input_tokens or 0) + (u.input_tokens_cache_read or 0) + (u.input_tokens_cache_write or 0)
    for t in p.get("tiers", []):
        if prompt > t["context"]:
            p = t
    return {
        "input": (u.input_tokens or 0) * p["input"] / 1e6,
        "output": (u.output_tokens or 0) * p["output"] / 1e6,
        "cache_read": (u.input_tokens_cache_read or 0) * p["input_cache_read"] / 1e6,
        "cache_write": (u.input_tokens_cache_write or 0) * p["input_cache_write"] / 1e6,
    }


def run_dir_files(run_dir: str) -> dict[str, bytes]:
    import fsspec

    fs, path = fsspec.core.url_to_fs(run_dir)
    out = {}
    for name in ["sample.json", "world.jsonl.gz", "world.log", "states.jsonl.gz", "program.log"]:
        if fs.exists(f"{path}/{name}"):
            with fs.open(f"{path}/{name}", "rb") as f:
                out[name] = f.read()
    return out


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(q * len(s)))], 2)


class Clock:
    """Converts between game ticks and seconds on the run's clock, through the timeline's samples
    (one every 100 ticks); beyond them, at the eval's tick rate."""

    def __init__(self, timeline: list[dict], tick_ms: int):
        self.ms = tick_ms
        self.knots: list[tuple[int, float]] = []
        for p in timeline:
            if not self.knots or (p["tick"] > self.knots[-1][0] and p["seconds"] > self.knots[-1][1]):
                self.knots.append((p["tick"], p["seconds"]))
        if not self.knots:
            self.knots = [(0, 0.0)]
        self.ticks = [k[0] for k in self.knots]
        self.secs = [k[1] for k in self.knots]

    def tick(self, seconds: float) -> int:
        i = bisect.bisect_right(self.secs, seconds) - 1
        if i < 0:
            return max(0, round(self.ticks[0] - (self.secs[0] - seconds) * 1000 / self.ms))
        if i >= len(self.knots) - 1:
            return round(self.ticks[-1] + (seconds - self.secs[-1]) * 1000 / self.ms)
        (t0, s0), (t1, s1) = self.knots[i], self.knots[i + 1]
        return round(t0 + (t1 - t0) * (seconds - s0) / (s1 - s0))

    def seconds(self, tick: float) -> float:
        i = bisect.bisect_right(self.ticks, tick) - 1
        if i < 0:
            return round(self.secs[0] - (self.ticks[0] - tick) * self.ms / 1000, 1)
        if i >= len(self.knots) - 1:
            return round(self.secs[-1] + (tick - self.ticks[-1]) * self.ms / 1000, 1)
        (t0, s0), (t1, s1) = self.knots[i], self.knots[i + 1]
        return round(s0 + (s1 - s0) * (tick - t0) / (t1 - t0), 1)


def timeline_of(raw: list[dict], end_tick: int | None) -> list[dict]:
    """The harness's timeline on the run's clock: seconds from the first sample, ticks clamped to
    the game's end (the last sample is read after the logout, a few ticks later, when the server
    has saved what the agent did before the end)."""
    if not raw:
        return []
    offset = raw[0]["seconds"]
    out: list[dict] = []
    for p in raw:
        q = {**p, "seconds": round(p["seconds"] - offset, 1)}
        if end_tick is not None and q["tick"] > end_tick:
            q["tick"] = end_tick
            if out:
                q["seconds"] = out[-1]["seconds"]
        if out and q["tick"] == out[-1]["tick"]:
            out[-1] = q
        else:
            out.append(q)
    return out


def change_points(timeline: list[dict]) -> list[dict]:
    """The timeline's first and last points and every point where a value or the attempt changed."""
    keep = [p for i, p in enumerate(timeline) if i == 0 or i == len(timeline) - 1 or (p["value"], p.get("accounts"), p.get("attempt")) != (timeline[i - 1]["value"], timeline[i - 1].get("accounts"), timeline[i - 1].get("attempt"))]
    return keep


def attempt_starts(timeline: list[dict]) -> list[tuple[int, int, float]]:
    """(attempt, tick, seconds) of each attempt's first sample."""
    out = []
    for p in timeline:
        a = p.get("attempt", 1)
        if not out or out[-1][0] != a:
            out.append((a, p["tick"], p["seconds"]))
    return out or [(1, 0, 0.0)]


def attempt_at(starts: list[tuple[int, int, float]], tick: int | None) -> int | None:
    if tick is None:
        return None
    a = starts[0][0]
    for attempt, t, _ in starts:
        if tick >= t:
            a = attempt
    return a


SDK_CALL = re.compile(r"\b(?:bot|sdk)\.(\w+)\(")


def category(tool: str, args: dict) -> str:
    """What a tool call was for, the same way for every agent."""
    if tool == "submit":
        return "submit"
    c = str(args.get("command") or args.get("cmd") or "")
    writes = bool(re.search(r"cat\s*>+\s*\S+\.(ts|js|mjs)", c) or re.search(r"<<\s*'?\w+'?", c))
    runs = bool(re.search(r"\bbun\s+(run\s+)?\S+\.(ts|js|mjs)", c)) and "/opt/sdk/cli.ts" not in c
    if writes and runs:
        return "write+run"
    if runs:
        return "run"
    if writes:
        return "write"
    if "/opt/sdk/cli.ts" in c:
        return "state"
    if re.match(r"\s*(sleep|tail|wait|ps\b|jobs)", c):
        return "wait"
    if re.search(r"\b(cat|grep|rg|sed|head|ls|find|less|wc|jq)\b", c):
        return "read"
    return "other"


def stopped_by_harness(error) -> bool:
    """A model call cut off because the harness ended the game (at the budget or when done)."""
    return error is not None and "operator" in str(error).lower()


# Wall time that passed between two of a sample's events while its working time did not, beyond
# this many seconds, is the machine paused (an orb paused mid-run), not Inspect waiting on a semaphore
PAUSE_SECONDS = 60


class RunTime:
    """Seconds on the run's clock (0 at the harness's first sample, its first "score over time"
    event) for a wall time: a model call's start, or a time in the run's logs. The harness's clock is
    monotonic, so it held still while the machine was paused; wall time didn't, and a turn timed by
    the wall after a pause would land past the end of the game. A pause shows in the sample's events
    as wall time passing between two events while Inspect's working time does not; that time is taken
    out. (Working time itself is no clock to use: it also leaves out semaphore waits, and drifts.)"""

    def __init__(self, sample):
        events = sorted((e for e in sample.events if getattr(e, "working_start", None) is not None), key=lambda e: e.timestamp)
        first = next((e for e in events if e.event == "info" and e.source == "score over time"), events[0] if events else None)
        self.t0 = first.timestamp.timestamp() if first else 0.0
        # Each pause as the wall span it took: after the work between the two events, up to the second
        self.pauses: list[tuple[float, float]] = []
        for a, b in zip(events, events[1:]):
            wall = (b.timestamp - a.timestamp).total_seconds()
            idle = wall - max(0.0, b.working_start - a.working_start)
            if idle > PAUSE_SECONDS:
                start = a.timestamp.timestamp()
                self.pauses.append((start, start + idle))
        # The working time between two events also leaves out Inspect's own waits, so a pause measured
        # by it can be off by seconds. The harness's samples ("score over time", "game over") say what
        # its own clock read at their wall time: after each pause, the median difference is the fix.
        first_seconds = first.data.get("seconds", 0.0) if first and isinstance(first.data, dict) else 0.0
        anchors = [
            (e.timestamp.timestamp(), e.data["seconds"] - first_seconds)
            for e in events
            if e.event == "info" and e.source in ("score over time", "game over") and isinstance(e.data, dict) and isinstance(e.data.get("seconds"), (int, float))
        ]
        self.fixes: list[tuple[float, float]] = []  # (from wall, seconds to add), one per pause
        for k, (_, resumed) in enumerate(self.pauses):
            until = self.pauses[k + 1][0] if k + 1 < len(self.pauses) else float("inf")
            off = sorted(truth - self.between(self.t0, w) for w, truth in anchors if resumed <= w < until)
            if off:
                self.fixes.append((resumed, off[len(off) // 2]))

    def between(self, a: float, b: float) -> float:
        """Seconds the run went on between two wall times (epoch seconds), pauses taken out."""
        if b < a:
            return -self.between(b, a)
        return (b - a) - sum(max(0.0, min(b, p1) - max(a, p0)) for p0, p1 in self.pauses)

    def wall(self, epoch: float) -> float:
        """A wall time (epoch seconds) on the run's clock."""
        fix = next((f for since, f in reversed(self.fixes) if epoch >= since), 0.0)
        return self.between(self.t0, epoch) + fix

    def of(self, event) -> float:
        """An event's start on the run's clock."""
        return self.wall(event.timestamp.timestamp())


def turns_of(sample, prices: dict, clock: Clock, starts, time: RunTime, end_tick: int | None) -> list[dict]:
    """The agent's turns, the same way for every agent: each model call (when it started on the
    run's clock, how long it took, its tokens and cost), the tool calls it made with their results,
    and how long until the next model call (the agent running its tools and code)."""
    results = {m.tool_call_id: m for m in sample.messages if m.role == "tool"}
    tool_events = {e.id: e for e in sample.events if e.event == "tool"}
    calls = [e for e in sample.events if e.event == "model"]
    turns = []
    for i, e in enumerate(calls):
        u = e.output.usage if e.output else None
        msg = e.output.message if e.output and e.output.choices else None
        actions = []
        for tc in (msg.tool_calls or []) if msg else []:
            r = results.get(tc.id)
            te = tool_events.get(tc.id)
            args = tc.arguments or {}
            text = args.get("command") or args.get("cmd") or json.dumps({k: v for k, v in args.items() if k not in ("intent", "i")})
            # The model's own few words on what the call is for: omp asks for one on every call (`i`,
            # or `intent`)
            intent = next((v.strip() for v in (args.get("intent"), args.get("i")) if isinstance(v, str) and v.strip()), None)
            actions.append({
                "tool": tc.function,
                "category": category(tc.function, args),
                "input": str(text)[:4000],
                "output": (r.text[:3000] if r else None),
                "error": (r.error.message[:500] if r and r.error else None),
                "seconds": round(te.working_time, 2) if te is not None and te.working_time is not None else None,
                "output_chars": len(r.text) if r else None,
                "truncated": bool(te is not None and te.truncated),
                "sdk_calls": sorted(set(SDK_CALL.findall(str(text)))),
                "intent": intent[:200] if intent else None,
            })
        # On the run's monotonic clock: a pause of the machine moves neither the call nor its gap
        at = round(time.of(e), 1)
        took = e.working_time or ((e.completed or e.timestamp) - e.timestamp).total_seconds()
        done = time.wall((e.completed or e.timestamp).timestamp())
        nxt = time.of(calls[i + 1]) if i + 1 < len(calls) else None
        # A call after the game ended (the agent's last word) sits at the game's end
        tick = clock.tick(at) if end_tick is None else min(clock.tick(at), end_tick)
        c = usage_cost(canonical_model(e.model), u, prices)
        harness = stopped_by_harness(e.error)
        turns.append({
            "at": at,
            "tick": tick,
            "attempt": attempt_at(starts, tick),
            "model": canonical_model(e.model),
            "model_seconds": round(took, 2),
            "then_seconds": round(nxt - done, 1) if nxt is not None else None,
            "input_tokens": u and (u.input_tokens + (u.input_tokens_cache_read or 0) + (u.input_tokens_cache_write or 0)),
            "input_uncached": u and u.input_tokens,
            "cache_read": u and (u.input_tokens_cache_read or 0),
            "cache_write": u and (u.input_tokens_cache_write or 0),
            "output_tokens": u and u.output_tokens,
            "reasoning_tokens": u and u.reasoning_tokens,
            "context_tokens": (e.output.input_context_tokens if e.output else None) or (u and (u.input_tokens + (u.input_tokens_cache_read or 0) + (u.input_tokens_cache_write or 0))),
            "cost": round(sum(c.values()), 6) if c else None,
            "stop_reason": "game_over" if harness else (msg and e.output.choices[0].stop_reason),
            "text": (msg.text[:2000] if msg and msg.text else None),
            "actions": actions,
            "error": None if harness else (str(e.error)[:300] if e.error else None),
        })
    return turns


def call_series(turns: list[dict], prices_known: bool) -> dict:
    """Per model call, in order: when (seconds, tick), latency, the gap after it, context size, the
    first tool's category, and cumulative cost and tokens after it."""
    s = {k: [] for k in ("seconds", "tick", "latency", "gap", "context", "category", "cost", "input_uncached", "cache_read", "cache_write", "output", "reasoning")}
    totals = Counter()
    for t in turns:
        s["seconds"].append(t["at"])
        s["tick"].append(t["tick"])
        s["latency"].append(t["model_seconds"])
        s["gap"].append(t["then_seconds"])
        s["context"].append(t["context_tokens"])
        s["category"].append(t["actions"][0]["category"] if t["actions"] else None)
        for k, src in (("cost", "cost"), ("input_uncached", "input_uncached"), ("cache_read", "cache_read"), ("cache_write", "cache_write"), ("output", "output_tokens"), ("reasoning", "reasoning_tokens")):
            totals[k] += t[src] or 0
            s[k].append(round(totals[k], 6) if k == "cost" else totals[k])
    if not prices_known:
        s["cost"] = [None] * len(turns)
    return s


def sdk_of(world_log: str, time: "RunTime", clock: Clock, end_tick: int | None) -> dict:
    """The rs-sdk actions from the gateway's log: every action with its time and result, binned per
    BUCKET ticks by function, and the times scripts connected. The harness's own logouts (sessions
    that only click the logout button) are left out."""
    sessions: list[dict] = []
    current = None
    for line in world_log.splitlines():
        if m := re.search(r"SDK connected: sdk-(\d+)-", line):
            current = {"seconds": round(time.wall(int(m.group(1)) / 1000), 1), "actions": []}
            sessions.append(current)
        elif (m := re.search(r"SDK action: (\w+) \(act-(\d+)-", line)) and current is not None:
            current["actions"].append([round(time.wall(int(m.group(2)) / 1000), 2), m.group(1), None, ""])
        elif (m := re.search(r"Action result: (success|failed)(.*)", line)) and current is not None and current["actions"] and current["actions"][-1][2] is None:
            current["actions"][-1][2] = m.group(1) == "success"
            current["actions"][-1][3] = m.group(2)
    agent = [s for s in sessions if not (s["actions"] and all(a[1] == "clickComponent" and "2458" in a[3] for a in s["actions"]))]
    agent = [s for s in agent if s["actions"] or end_tick is None or clock.tick(s["seconds"]) <= end_tick]
    functions: list[str] = []
    bins: dict[tuple[int, int], list[int]] = {}
    mix: dict[str, list[int]] = {}
    for s in agent:
        for t, fn, ok, _ in s["actions"]:
            tick = clock.tick(t)
            if end_tick is not None and tick > end_tick:
                continue
            if fn not in functions:
                functions.append(fn)
            b = bins.setdefault((tick // BUCKET * BUCKET, functions.index(fn)), [0, 0])
            b[0 if ok else 1] += 1
            mix.setdefault(fn, [0, 0])[0 if ok else 1] += 1
    return {
        "functions": functions,
        "bins": [[t, f, ok, failed] for (t, f), (ok, failed) in sorted(bins.items())],
        "scripts": [s["seconds"] for s in agent],
        "mix": mix,
    }


def world_of(raw: bytes, account: str, start_tick: int | None, end_tick: int | None) -> dict:
    """Our account in the world recording: where it was every tick it moved, what it did per BUCKET
    ticks, its deaths and teleports, and the NPCs it faced. Ticks count from start_tick (the tick
    the agent got the game; when the harness didn't record it, the tick the account joined)."""
    # Streamed: a long team run's recording is a gigabyte once unpacked
    msgs = (json.loads(line) for line in gzip.open(io.BytesIO(raw), "rt") if line.strip())
    slot = pos = None
    path: list[list[int]] = []  # [tick, x, z, level, jump]
    buckets: dict[int, list[int]] = {}  # tick -> [moving, running, animations, tiles]
    anims: dict[int, Counter] = {}
    deaths, teleports, faced = [], [], []
    npc_type: dict[int, int] = {}
    for m in msgs:
        if m["t"] == "roster":
            for row in m.get("p") or m.get("j") or []:
                if str(row[1]).lower() == account.lower():
                    slot = row[0]
                    if start_tick is None:
                        start_tick = m["k"]
            continue
        if m["t"] != "tick" or start_tick is None:
            continue
        k = m["k"] - start_tick
        for n in m.get("n", ()):
            if "t" in n:
                npc_type[n["i"]] = n["t"]
        if end_tick is not None and k > end_tick:
            break
        me = next((p for p in m.get("p", ()) if p["i"] == slot), None)
        if me is None:
            if k >= 0 and not path and pos is not None:
                path.append([k, *pos, 1])
            continue
        jump = moved = False
        old = pos
        if "x" in me:
            pos = (me["x"], me["z"], me.get("l", 0))
            moved = True
            jump = old is None or me.get("f") == 1 or bool(me.get("tp")) or abs(pos[0] - old[0]) + abs(pos[1] - old[1]) > 2
        elif "m" in me and pos is not None:
            x, z, level = pos
            for d in me["m"]:
                x += DX[d]
                z += DZ[d]
            pos = (x, z, level)
            moved = True
        if k < 0:  # before the agent got the game: only follow where the account is
            continue
        if not path and pos is not None and (not moved or old is not None):
            path.append([k, *(old if moved else pos), 1])
        if moved and old is not None and (me.get("tp") or me.get("f") == 1) and abs(pos[0] - old[0]) + abs(pos[1] - old[1]) > JUMP:
            teleports.append([k, *pos])
        b = buckets.setdefault(k // BUCKET * BUCKET, [0, 0, 0, 0])
        if "m" in me and not me.get("tp"):
            b[0] += 1
            b[3] += len(me["m"])
            if len(me["m"]) == 2:
                b[1] += 1
        if "an" in me and me["an"][0] != -1:
            b[2] += 1
            anims.setdefault(k // BUCKET * BUCKET, Counter())[me["an"][0]] += 1
            if me["an"][0] == DEATH_ANIM and (not deaths or k - deaths[-1] > 10):
                deaths.append(k)
        if "fe" in me and 0 <= me["fe"] < 32768 and me["fe"] in npc_type:
            faced.append((k, npc_type[me["fe"]]))
        if moved and pos is not None:
            path.append([k, *pos, 1 if jump else 0])
    return {"start_tick": start_tick, "path": path, "buckets": buckets, "anims": anims, "deaths": deaths, "teleports": teleports, "faced": faced}


def downsample(path: list[list[int]], every: int) -> list[list[int]]:
    """One point per `every` ticks, plus every jump (with the point before it, so a line stops
    where the jump began) and the last point. A jump point carries a fifth element, 1."""
    out: list[list[int]] = []
    for i, p in enumerate(path):
        nxt_jump = i + 1 < len(path) and path[i + 1][4]
        if not out or p[4] or nxt_jump or i == len(path) - 1 or p[0] - out[-1][0] >= every:
            out.append(p[:4] + ([1] if p[4] and out else []))
    return out


SEQ_NAMES: dict[int, str] | None = None


def seq_names() -> dict[int, str]:
    """Animation names from rs-sdk's content (RS_SDK_CONTENT, else the checkouts image/build.sh and
    the README use); empty when there is none here."""
    global SEQ_NAMES
    if SEQ_NAMES is None:
        SEQ_NAMES = {}
        for root in [os.environ.get("RS_SDK_CONTENT"), SITE.parent / ".cache/rs-sdk/server/content", Path.home() / "src/rs-sdk/server/content"]:
            if root and (Path(root) / "pack/seq.pack").exists():
                for line in (Path(root) / "pack/seq.pack").read_text().splitlines():
                    i, _, name = line.partition("=")
                    if i.isdigit():
                        SEQ_NAMES[int(i)] = name
                break
    return SEQ_NAMES


def quest_done(quest: dict, varps: dict) -> bool:
    for alt in quest["complete"]:
        v = int(varps.get(str(alt["varp"]), 0))
        if "bits" in alt:
            lo, hi = alt["bits"]
            v = (v >> lo) & ((1 << (hi - lo + 1)) - 1)
        if v == alt["value"] if alt["op"] == "eq" else v >= alt["value"]:
            return True
    return False


def states_of(raw: bytes | None, end_tick: int | None) -> list[dict]:
    """The accounts' saved states over time (harness record_state), each record made whole: [{tick,
    seconds, attempt, accounts: {name: state}}]. Seconds are on the harness's clock (not shifted)."""
    if not raw:
        return []
    out, now = [], {}
    for line in gzip.open(io.BytesIO(raw), "rt"):
        if not line.strip():
            continue
        r = json.loads(line)
        for name, change in r["accounts"].items():
            s = now.setdefault(name, {"xp": {}, "varps": {}, "inv": {}, "worn": {}, "bank": {}})
            for k, v in change.items():
                if isinstance(v, dict):
                    s[k] = {i: n for i, n in {**s.get(k, {}), **v}.items() if n}
                else:
                    s[k] = v
        out.append({**r, "tick": min(r["tick"], end_tick) if end_tick is not None else r["tick"], "accounts": json.loads(json.dumps(now))})
    return out


HELD_TABLES = ("inv", "bank", "worn")


def held_of(states: list[dict]) -> dict[str, list[dict]]:
    """Each account's items and skill levels over time, as the changes the run page replays:
    {account: [{tick, inv?, bank?, worn?, levels?}]}, each table {id: count} (or {skill: level}) of
    what changed at that tick, 0 for gone."""
    out: dict[str, list[dict]] = {}
    before: dict[str, dict] = {}
    for r in states:
        for name, st in r["accounts"].items():
            now = {**{k: st[k] for k in HELD_TABLES}, "levels": {k: level_of(v) for k, v in st["xp"].items()}}
            was = before.get(name, {k: {} for k in now})
            change = {}
            for k, table in now.items():
                diff = {i: n for i, n in table.items() if was[k].get(i) != n} | {i: 0 for i in was[k] if i not in table}
                if diff:
                    change[k] = diff
            before[name] = now
            if not change:
                continue
            series = out.setdefault(name, [])
            if series and series[-1]["tick"] == r["tick"]:
                for k, diff in change.items():
                    series[-1][k] = {**series[-1].get(k, {}), **diff}
            else:
                series.append({"tick": r["tick"], **change})
    return out


def wealth_of(state: dict, items: dict) -> int:
    """An account's store value of what it holds, as the team wealth eval counts it (a note at its item's value)."""
    return sum(n * items.get(str(i), {}).get("cost", 0) for k in HELD_TABLES for i, n in state[k].items())


def wealth_series(states: list[dict], items: dict) -> dict[str, list[list[int]]]:
    """Each account's wealth over time: [tick, value] where it changed."""
    out: dict[str, list[list[int]]] = {}
    for r in states:
        for name, st in r["accounts"].items():
            v, series = wealth_of(st, items), out.setdefault(name, [])
            if not series or series[-1][1] != v:
                if series and series[-1][0] == r["tick"]:
                    series[-1][1] = v
                else:
                    series.append([r["tick"], v])
    return out


def held_at_end(states: list[dict], items: dict) -> dict:
    """What the run ended with, for the eval's views across runs: every item held (a note as the item
    it notes), summed over the accounts and where they kept it, and each skill's level (the best
    account's)."""
    if not states:
        return {}
    held, levels = Counter(), {}
    for st in states[-1]["accounts"].values():
        for k in HELD_TABLES:
            for i, n in st[k].items():
                held[str(items.get(str(i), {}).get("unnoted", i))] += n
        for skill, xp in st["xp"].items():
            levels[skill] = max(levels.get(skill, 1), level_of(xp))
    return {"items": dict(held), "levels": levels}


def xp_series(states: list[dict]) -> dict[str, list[list[float]]]:
    """XP per skill over time, summed over the accounts: [tick, xp] where it changed."""
    out: dict[str, list[list[float]]] = {}
    for r in states:
        total = Counter()
        for s in r["accounts"].values():
            total.update(s["xp"])
        for skill in set(total) | set(out):
            v = round(total.get(skill, 0), 1)
            series = out.setdefault(skill, [])
            if not series or series[-1][1] != v:
                if series and series[-1][0] == r["tick"]:
                    series[-1][1] = v
                else:
                    series.append([r["tick"], v])
    return out


def quests_of(base: str, timeline: list[dict], states: list[dict], world: dict | None, quests: list[dict], starts) -> list[dict]:
    """Quests completed and when. From the saved varps when the harness recorded the states
    ('varp'); else, for quest points, guessed from each jump, where the account was and whom it last spoke to ('inferred')."""
    by_id = {q["id"]: q for q in quests}
    done: list[dict] = []
    if states:
        prev: dict[str, set[str]] = {}
        for i, r in enumerate(states):
            reset = i == 0 or r.get("attempt") != states[i - 1].get("attempt")
            for name, s in r["accounts"].items():
                now = {q["id"] for q in quests if quest_done(q, s["varps"])}
                if not reset:  # a reset (a new attempt) puts the account back: nothing is newly done
                    for qid in sorted(now - prev.get(name, set())):
                        q = by_id[qid]
                        done.append({"quest": qid, "name": q["name"], "qp": q["qp"], "tick": r["tick"], "attempt": r.get("attempt", 1), "account": name, "source": "varp"})
                prev[name] = now
        return done
    if base != "quest_points" or not world:
        return done
    path, faced = world["path"], world["faced"]
    ticks = [p[0] for p in path]
    taken: set[str] = set()
    for prev, p in zip(timeline, timeline[1:]):
        delta = p["value"] - prev["value"]
        if delta <= 0 or p.get("attempt") != prev.get("attempt"):
            continue
        lo, hi = prev["tick"], p["tick"]
        near = [q for q in path[max(0, bisect.bisect_left(ticks, lo - BUCKET) - 1): bisect.bisect_right(ticks, hi)]]
        spoke = [(t, n) for t, n in faced if lo - 6 * BUCKET <= t <= hi]
        scored = []
        for qid, (npcs, (qx, qz)) in QUEST_HINTS.items():
            q = by_id.get(qid)
            if q is None or q["qp"] != delta or qid in taken:
                continue
            dist = min((abs(x - qx) + abs(z - qz) for _, x, z, _, _ in near), default=None)
            last = max((t for t, n in spoke if n in npcs), default=None)
            at = dist is not None and dist <= 30
            if at or last is not None:
                scored.append((at and last is not None, at, last or -1, qid))
        best = max(scored, default=None)
        q = by_id.get(best[3]) if best else None
        if q:
            taken.add(q["id"])
        done.append({"quest": q and q["id"], "name": q and q["name"], "qp": delta, "tick": hi, "attempt": p.get("attempt", 1), "account": None, "source": "inferred"})
    return done


def reached(spec: dict, stage: int, n: int) -> bool:
    """Whether an account at this stage of the quest has been through step n. On a quest with ways
    (one per gang), a step on one way is passed only by a later stage on the same way."""
    if stage < n:
        return False
    way = next((w for w in spec.get("ways", []) if n in w), None)
    return way is None or stage in way


def steps_of(base: str, states: list[dict]) -> list[dict]:
    """The eval's own events from the saved states (EVAL_STEPS): each quest stage the first time the
    quest's varp reaches it, and the first time the quest points reach what the quest needs. A
    stage skipped between two samples is reached at the later one."""
    spec = EVAL_STEPS.get(base)
    if not spec or not states:
        return []
    out: list[dict] = []
    seen: set = set()
    for i, r in enumerate(states):
        if i and r.get("attempt") != states[i - 1].get("attempt"):
            seen = set()
        stages = [int(s["varps"].get(spec["varp"], 0)) for s in r["accounts"].values()]
        qp = max(int(s["varps"].get(QP_VARP, 0)) for s in r["accounts"].values())
        if qp >= spec["qp"] and "qp" not in seen:
            seen.add("qp")
            out.append({"tick": r["tick"], "seconds": r["seconds"], "kind": "qp", "qp": spec["qp"], "quest": spec["quest"]})
        for n, name in spec["stages"].items():
            if any(reached(spec, stage, n) for stage in stages) and n not in seen:
                seen.add(n)
                out.append({"tick": r["tick"], "seconds": r["seconds"], "kind": "stage", "quest": spec["quest"], "stage": n, "name": name})
    return out


def milestone_marks(m: dict) -> dict:
    """A milestone as the site lists it: its id and label, and what the site draws beside it (an
    item's sprite, a quest's icon or a skill's)."""
    out = {"id": m["id"], "label": m["label"]}
    if "item" in m:
        out["item"] = m["item"][0]
    elif "quest" in m:
        out["quest"] = m["quest"]
    elif "skill" in m and m["skill"][0]:
        out["skill"] = m["skill"][0]
    return out


def milestones_of(base: str, states: list[dict], timeline: list[dict], names: list[str], quests: list[dict], items: dict) -> dict[str, int] | None:
    """The tick each of the eval's MILESTONES was first reached, read from the accounts' saved
    states (or, for `value`, the run's timeline); None for a run without states or an eval without
    milestones."""
    specs = MILESTONES.get(base)
    if not specs or not states:
        return None
    by_id = {q["id"]: q for q in quests}
    steps = EVAL_STEPS.get(base)

    def holds(m: dict, accounts: dict) -> bool:
        if "each_wealth" in m:
            return all(n in accounts and wealth_of(accounts[n], items) >= m["each_wealth"] for n in names)
        for s in accounts.values():
            if "quest" in m and quest_done(by_id[m["quest"]], s["varps"]):
                return True
            if "qp" in m and int(s["varps"].get(QP_VARP, 0)) >= m["qp"]:
                return True
            if "stage" in m and steps:
                stage = int(s["varps"].get(steps["varp"], 0))
                if any(reached(steps, stage, n) for n in m["stage"]) or quest_done(by_id[steps["quest"]], s["varps"]):
                    return True
            if "skill" in m:
                skill, level = m["skill"]
                if any(level_of(xp) >= level for k, xp in s["xp"].items() if skill in (None, k)):
                    return True
            if "item" in m and any(str(i) in s[k] for k in HELD_TABLES for i in m["item"]):
                return True
        return False

    at: dict[str, int] = {}
    for m in specs:
        if "value" in m:
            t = next((p["tick"] for p in timeline if (p["value"] or 0) >= m["value"]), None)
            if t is not None:
                at[m["id"]] = t
    todo = [m for m in specs if "value" not in m]
    for r in states:
        for m in todo:
            if m["id"] not in at and holds(m, r["accounts"]):
                at[m["id"]] = r["tick"]
    return {m["id"]: at[m["id"]] for m in specs if m["id"] in at}


def activity_of(world: dict, sdk: dict | None, end_tick: int | None) -> list[list]:
    """Per BUCKET ticks: [tick, ticks moving, ticks running, animations started, tiles walked, the
    most common animation's name (or id), SDK actions]."""
    names = seq_names()
    sdk_count = Counter()
    for t, _, ok, failed in (sdk or {}).get("bins", []):
        sdk_count[t] += ok + failed
    last = (end_tick if end_tick is not None else max(world["buckets"], default=0)) // BUCKET * BUCKET
    rows = []
    for t in range(0, last + 1, BUCKET):
        moving, running, anims, tiles = world["buckets"].get(t, [0, 0, 0, 0])
        top = world["anims"].get(t, Counter()).most_common(1)
        anim = (names.get(top[0][0], str(top[0][0])) if top else None)
        rows.append([t, moving, running, anims, tiles, anim, sdk_count.get(t, 0)])
    return rows


def last_answer(sample) -> str | None:
    for m in reversed(sample.messages):
        if m.role == "assistant" and m.text:
            return m.text[:4000]
    return None


def grid_of(budget: int, attempts: int) -> list[int]:
    end = budget * attempts
    return [round(i * end / (GRID - 1)) for i in range(GRID)]


def resample(grid: list[int], timeline: list[dict], clock: Clock, turns: list[dict], end_tick: int | None, has_cost: bool) -> dict:
    """One run on the eval's tick grid: the value held, the clock's seconds and the cost spent by
    then; null past the run's end."""
    ticks = [p["tick"] for p in timeline]
    done_at = [t["at"] + t["model_seconds"] for t in turns]
    cum, total = [], 0.0
    for t in turns:
        total += t["cost"] or 0
        cum.append(total)
    order = sorted(range(len(turns)), key=lambda i: done_at[i])
    done_sorted = [done_at[i] for i in order]
    cum_sorted, running = [], 0.0
    for i in order:
        running += turns[i]["cost"] or 0
        cum_sorted.append(running)
    out = {"seconds": [], "cost": [], "value": []}
    for g in grid:
        if end_tick is None or g > end_tick or not timeline:
            out["seconds"].append(None)
            out["cost"].append(None)
            out["value"].append(None)
            continue
        i = bisect.bisect_right(ticks, g) - 1
        s = clock.seconds(g)
        j = bisect.bisect_right(done_sorted, s) - 1
        out["seconds"].append(s)
        out["value"].append(timeline[i]["value"] if i >= 0 else None)
        out["cost"].append(round(cum_sorted[j], 5) if j >= 0 else 0.0 if has_cost else None)
    return out


def export_sample(log, info, s, prices: dict, quests: list[dict], items: dict, out: Path, solver: str, solver_params: dict, thinking: str | None) -> tuple[dict, dict, dict, dict]:
    spec = log.eval
    m = s.metadata
    attempts = m.get("attempts", 1)
    eval_id = eval_of(spec.task, attempts)
    base = eval_base(spec.task)
    main_score = next((sc for name, sc in s.scores.items() if name == "ticks_to_target"), next(iter(s.scores.values())))
    md = main_score.metadata or {}
    files = run_dir_files(m["run_dir"]) if m.get("run_dir") else {}
    if m.get("run_dir") and not files:
        # Logs moved off the machine that ran them: the run folder sits beside its log as it did there
        # (<log without .eval>/<sample>-<epoch>)
        files = run_dir_files(f"{info.name.removesuffix('.eval')}/{m['run_dir'].rstrip('/').split('/')[-1]}")
    game = m.get("game") or {}
    end_tick = game.get("ticks")
    tick_ms = int(m["world"]["NODE_TICKRATE"])
    raw_timeline = m.get("timeline") or []
    offset = raw_timeline[0]["seconds"] if raw_timeline else 0.0
    timeline = timeline_of(raw_timeline, end_tick)
    clock = Clock(timeline, tick_ms)
    starts = attempt_starts(timeline)
    time = RunTime(s)
    turns = turns_of(s, prices, clock, starts, time, end_tick)
    model_events = [e for e in s.events if e.event == "model"]
    usage = s.model_usage or {}
    account = m["accounts"][0]["username"]
    run_id = f"{spec.run_id[:8]}-{spec.task_id[:6]}-{s.id}-{s.epoch}"
    agent_version = solver_params.get("version")

    world = world_of(files["world.jsonl.gz"], account, game.get("start_tick"), end_tick) if "world.jsonl.gz" in files else None
    # A team's other accounts: where each went, on the same clock as the first
    names = [a["username"] for a in m["accounts"]]
    others = {n: world_of(files["world.jsonl.gz"], n, world["start_tick"], end_tick)["path"] for n in names[1:]} if world else {}
    sdk = sdk_of(files["world.log"].decode(errors="replace"), time, clock, end_tick) if "world.log" in files else None
    states = states_of(files.get("states.jsonl.gz"), end_tick)
    for r in states:
        r["seconds"] = round(r["seconds"] - offset, 1)
    quests_done = quests_of(base, timeline, states, world, quests, starts)
    xp = xp_series(states) if states else None

    # Events, on both clocks.
    events: list[dict] = []
    for a, t, sec in starts:
        if a > 1 or attempts > 1:
            events.append({"tick": t, "seconds": sec, "kind": "attempt", "attempt": a})
    for sec in (sdk or {}).get("scripts", []):
        events.append({"tick": clock.tick(sec), "seconds": sec, "kind": "script"})
    if world:
        for t in world["deaths"]:
            events.append({"tick": t, "seconds": clock.seconds(t), "kind": "death"})
        for t, x, z, level in world["teleports"]:
            events.append({"tick": t, "seconds": clock.seconds(t), "kind": "teleport", "x": x, "z": z, "level": level})
    for q in quests_done:
        events.append({"tick": q["tick"], "seconds": clock.seconds(q["tick"]), "kind": "quest", "quest": q["quest"], "name": q["name"], "qp": q["qp"], "source": q["source"]})
    events.extend(steps_of(base, states))
    if states:
        levels: dict[tuple[str, str], int] = {}
        for i, r in enumerate(states):
            for name, st in r["accounts"].items():
                for skill, v in st["xp"].items():
                    lv = level_of(v)
                    if i and lv > levels.get((name, skill), 1):
                        events.append({"tick": r["tick"], "seconds": r["seconds"], "kind": "level", "skill": skill, "level": lv})
                    levels[(name, skill)] = lv
    events.sort(key=lambda e: (e["tick"], e["kind"]))

    activity = activity_of(world, sdk, end_tick) if world else None
    path = world["path"] if world else []

    # Metrics.
    model_turns = [t for t in turns if t["stop_reason"] != "game_over" or t["output_tokens"]]
    latencies = [t["model_seconds"] for t in model_turns]
    gaps = [t["then_seconds"] for t in turns if t["then_seconds"] is not None]
    tool_mix = Counter(a["category"] for t in turns for a in t["actions"])
    tool_names = Counter(a["tool"] for t in turns for a in t["actions"])
    tool_errors = Counter()
    for e in s.events:
        if e.event == "tool" and e.error and e.error.type != "cancelled":
            tool_errors[e.error.type] += 1
    in_uncached = sum(u.input_tokens or 0 for u in usage.values())
    cache_read = sum(u.input_tokens_cache_read or 0 for u in usage.values())
    cache_write = sum(u.input_tokens_cache_write or 0 for u in usage.values())
    all_in = in_uncached + cache_read + cache_write
    # Priced call by call, as a call's prompt size can put it in a dearer tier
    costs = [usage_cost(canonical_model(e.model), e.output.usage, prices) for e in s.events if e.event == "model" and e.output and e.output.usage]
    cost_by = {k: round(sum(c[k] for c in costs), 5) for k in ("input", "output", "cache_read", "cache_write")} if costs and all(costs) else None
    first = next((p for p in timeline if p["value"] != timeline[0]["value"]), None) if timeline else None
    buckets = (world or {}).get("buckets", {})
    sdk_by_bucket = {r[0]: r[6] for r in activity or []}
    played = [t for t in range(0, (end_tick or 0) + 1, BUCKET)] if end_tick else []
    idle = [t for t in played if not any(buckets.get(t, [0, 0, 0, 0])[:3]) and not sdk_by_bucket.get(t)]
    model_seconds = sum(latencies)
    metrics = {
        "first_progress_tick": first and first["tick"],
        "first_progress_seconds": first and first["seconds"],
        "input_uncached": in_uncached,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "reasoning_tokens": sum(u.reasoning_tokens or 0 for u in usage.values()) if any(u.reasoning_tokens is not None for u in usage.values()) else None,
        "cache_hit_rate": round(cache_read / all_in, 4) if all_in else None,
        "max_context_tokens": max((t["context_tokens"] or 0 for t in turns), default=None) or None,
        "cost_by": cost_by,
        "wall_seconds": round(s.total_time, 1) if s.total_time is not None else None,
        # Wall time to the first sample, a pause of the machine taken out
        "setup_seconds": round(time.between(datetime.fromisoformat(str(s.started_at)).timestamp(), time.t0), 1) if s.started_at else None,
        "latency_p50": pct(latencies, 0.5),
        "latency_p90": pct(latencies, 0.9),
        "gap_p50": pct(gaps, 0.5),
        "gap_p90": pct(gaps, 0.9),
        "tool_seconds": round(sum(gaps), 1),
        "model_share": round(model_seconds / (model_seconds + sum(gaps)), 3) if model_seconds + sum(gaps) > 0 and turns else None,
        "stop_reasons": dict(Counter(t["stop_reason"] for t in turns if t["stop_reason"])),
        "model_errors": sum(1 for t in turns if t["error"]),
        "tool_mix": dict(tool_mix),
        "tool_names": dict(tool_names),
        "tool_errors": dict(tool_errors),
        "sdk_actions": sum(ok + failed for ok, failed in sdk["mix"].values()) if sdk else None,
        "sdk_failed": sum(failed for _, failed in sdk["mix"].values()) if sdk else None,
        "sdk_mix": sdk["mix"] if sdk else None,
        "scripts_run": len(sdk["scripts"]) if sdk else None,
        "tiles_walked": sum(b[3] for b in buckets.values()) if world else None,
        "moving_ticks": sum(b[0] for b in buckets.values()) if world else None,
        "running_ticks": sum(b[1] for b in buckets.values()) if world else None,
        "idle_share": round(len(idle) / len(played), 3) if world and played else None,
        "teleports": len(world["teleports"]) if world else None,
        "deaths": len(world["deaths"]) if world else None,
        "regions_visited": len({(x >> 6, z >> 6) for _, x, z, _, _ in path}) if world else None,
        "quests": quests_done,
    }

    run = {
        "id": run_id,
        "eval": eval_id,
        "agent": solver,
        "agent_name": agent_name(solver),
        "agent_params": solver_params,
        "thinking": thinking,
        "agent_version": agent_version,
        "model": canonical_model(spec.model),
        "vendor": vendor_of(canonical_model(spec.model)),
        "epoch": s.epoch,
        "started": spec.created,
        "sample_started": str(s.started_at) if s.started_at else None,
        "commit": spec.revision.commit if spec.revision else None,
        "batch": Path(info.name).parent.name,
        "eval_set_id": spec.eval_set_id,
        "success": main_score.value == 1 if "target" in md else None,
        "score": main_score.value,
        "scores": {k: v.value for k, v in s.scores.items()},
        "ticks": md.get("ticks"),
        "seconds": md.get("seconds"),
        "budget_ticks": m["budget_ticks"],
        "tick_ms": tick_ms,
        "attempts": attempts,
        "attempt_results": md.get("attempts"),
        # A game whose agent stopped because its last model call timed out or failed says so, not that it chose to stop
        "ended_by": (
            ("model timed out" if "timed out" in model_events[-1].error else "model error")
            if game.get("ended_by") == "agent finished" and (m.get("omp") or {}).get("exit") != 0
            and model_events and model_events[-1].error and "ancel" not in model_events[-1].error
            else game.get("ended_by")
        ),
        "model_timeouts": sum("timed out" in (e.error or "") for e in model_events),
        # Other calls that failed (a 5xx or a rejected request), not the one the game's end cancels
        "model_errors": sum(bool(e.error) and "timed out" not in e.error and "ancel" not in e.error for e in model_events),
        "limit": s.limit.type if s.limit else None,
        "game_ticks": end_tick,
        "game_seconds": round(game["seconds"] - offset, 1) if game.get("seconds") is not None else None,
        "final_value": timeline[-1]["value"] if timeline else None,
        "target": m.get("target"),
        "model_calls": len(turns),
        "tool_calls": sum(len(t["actions"]) for t in turns),
        "model_seconds": round(sum(t["model_seconds"] for t in turns), 1),
        "output_tokens_per_second": round(sum(t["output_tokens"] or 0 for t in turns) / max(1e-9, sum(t["model_seconds"] for t in turns if t["output_tokens"])), 1) if turns else None,
        "input_tokens": all_in,
        "output_tokens": sum(u.output_tokens for u in usage.values()),
        "cost": round(sum(cost_by.values()), 5) if cost_by else None,
        "has_replay": "world.jsonl.gz" in files,
        "account": account,
        "accounts": names,
        "start_tick": game.get("start_tick") or (world and world["start_tick"]),
        "screenshot": f"runs/{run_id}.jpg" if (out / "runs" / f"{run_id}.jpg").exists() else None,
        "metrics": metrics,
        # The tick each of the eval's milestones was first reached ({id: tick}); None without states
        "milestones": milestones_of(base, states, timeline, names, quests, items),
    }
    evl = {
        "id": eval_id, "base": base, "title": eval_title(eval_id), "measure": MEASURES.get(base, "Value"),
        "goal": s.input if isinstance(s.input, str) else str(s.input), "budget_ticks": m["budget_ticks"], "tick_ms": tick_ms,
        # The whole prompt the agent got: the goal and the harness's note on the machine, as omp.py joins them
        "prompt": "\n\n".join(msg.text for msg in s.messages if msg.role == "user") or None,
        # The game server's settings for the eval (tick rate, Grand Exchange)
        "world": m.get("world"),
        "attempts": attempts, "target": m.get("target"), "accounts": [a["username"] for a in m["accounts"]], "task_file": spec.task_file,
        # Where the character starts: its start save and the first tile it was recorded on
        "start": {"save": m["accounts"][0].get("save"), "tile": path[0][1:3] if path else None},
        # What every run passes on its way to the score, in order (MILESTONES)
        "milestones": [milestone_marks(x) for x in MILESTONES.get(base, [])],
    }
    detail = {
        **run,
        "goal": evl["goal"],
        "prompt": evl["prompt"],
        "timeline": change_points(timeline),
        "score_metadata": {k: v.metadata for k, v in s.scores.items()},
        "turns": turns,
        "path": downsample(path, PATH_EVERY),
        **({"paths": {n: downsample(q, PATH_EVERY) for n, q in others.items()}} if others else {}),
        "series": {
            "calls": call_series(turns, run["cost"] is not None),
            "sdk": {"bucket_ticks": BUCKET, "functions": sdk["functions"], "bins": sdk["bins"]} if sdk else None,
            "activity": {"bucket_ticks": BUCKET, "rows": activity} if activity is not None else None,
            "xp": xp,
            # Each account's wealth over time, on the eval that counts it
            "wealth": wealth_series(states, items) if states and items and base == "team_wealth" else None,
        },
        "held": held_of(states) if states else None,
        "events": events,
        "has_states": bool(states),
        "answer": last_answer(s),
        "program_output": (m.get("program") or {}).get("output"),
        "log": Path(info.name).name,
    }
    (out / "runs" / f"{run_id}.json").write_text(json.dumps(detail, separators=(",", ":")))
    if "world.jsonl.gz" in files:
        (out / "runs" / f"{run_id}.world.jsonl.gz").write_bytes(files["world.jsonl.gz"])
    grid = resample(grid_of(m["budget_ticks"], attempts), timeline, clock, turns, end_tick, run["cost"] is not None)
    grid["path"] = downsample(path, EVAL_PATH_EVERY)
    grid["end"] = held_at_end(states, items)
    # The run's quests in the order it finished them, and (on an eval with a target) its stages and
    # the quest points it needed, for the eval's Quests view
    grid["quests"] = [{k: e[k] for k in ("tick", "kind", "quest", "name", "qp", "stage", "source") if k in e} for e in events if e["kind"] in ("quest", "stage", "qp")]
    if others:
        grid["paths"] = {n: downsample(q, EVAL_PATH_EVERY) for n, q in others.items()}
    return run, evl, detail, grid



# What site/summarize.py measured of each run, as the site's Behaviour and Compare measures
FACT_KEYS = (
    "subagents", "compactions", "deaths", "first_game_action_minutes", "first_score_minutes", "flat_end_minutes",
    "quit_minutes_early", "server_source_reads", "web_searches", "files_written", "map_regions_visited",
    "most_accounts_at_once", "detached_processes", "longest_silence_minutes", "scripts_run",
)



def resolved(sample):
    """A sample with its attachments resolved, but not its model calls' inputs: each call's input is
    the whole conversation so far, which nothing here reads, and expanding it for a run of thousands
    of calls (Hero's Quest) took gigabytes."""
    from inspect_ai.log._condense import resolve_sample_attachments

    if sample.events_data:
        sample = sample.model_copy(update={"events_data": {**sample.events_data, "messages": []}})
    return resolve_sample_attachments(sample, "core")

def add_told(out: Path, runs: list[dict], evals: dict) -> None:
    """Each run's sentence and measured facts, and each eval's note, from site/summarize.py's
    files beside the data (kept across exports): runs/<id>.summary.json and .facts.json,
    evals/<id>.compare.json."""
    for r in runs:
        summary, facts = out / "runs" / f"{r['id']}.summary.json", out / "runs" / f"{r['id']}.facts.json"
        told = json.loads(summary.read_text()) if summary.exists() else {}
        r["summary"] = told.get("summary")
        f = json.loads(facts.read_text()) if facts.exists() else None
        r["facts"] = {k: f.get(k) for k in FACT_KEYS} if f else None
    for eval_id, e in evals.items():
        compare = out / "evals" / f"{eval_id}.compare.json"
        e["note"] = json.loads(compare.read_text()).get("note") if compare.exists() else None

def write_json(path: Path, data) -> None:
    """Written beside the file and moved over it, so the site never reads half a file."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, path)


def export_logs(log_dirs: list[str], price_source: str, out: Path) -> None:
    """Exports each log once: its runs' files (runs/<id>.json and the recording) and its row,
    rows/<log>.json, with everything the index and the eval files need of it (its runs as index.json
    lists them, its evals, each run on the eval's tick grid, the items its runs held, and its models'
    prices, facts and logos). A row is kept while its log and this script are unchanged. A held log
    (failed, stopped, scripted, thinking off) has a row with no runs."""
    from inspect_ai.log import list_eval_logs, read_eval_log

    (out / "runs").mkdir(parents=True, exist_ok=True)
    (out / "rows").mkdir(parents=True, exist_ok=True)
    quests = json.loads(QUESTS.read_text()) if QUESTS.exists() else []
    items = json.loads(ITEMS.read_text()) if ITEMS.exists() else {}
    code = hashlib.sha256(Path(__file__).read_bytes() + QUESTS.read_bytes() + ITEMS.read_bytes() if QUESTS.exists() and ITEMS.exists() else Path(__file__).read_bytes()).hexdigest()[:16]
    catalog = None
    for info in [info for log_dir in log_dirs for info in list_eval_logs(log_dir)]:
        name = Path(info.name).name
        path = out / "rows" / f"{name.removesuffix('.eval')}.json"
        key = hashlib.sha256(f"{code}|{name}|{info.size}|{info.mtime}|{price_source}".encode()).hexdigest()[:32]
        if path.exists():
            row = json.loads(path.read_text())
            if row.get("key") == key and all((out / "runs" / f"{r['id']}.json").exists() for r in row["runs"]):
                continue
        row = {"key": key, "log": name, "runs": [], "evals": [], "grids": [], "seen": [], "prices": {}, "models": {}, "providers": {}}
        # One log in memory at a time: a long run's log alone takes a gigabyte or more
        log = None
        gc.collect()
        log = read_eval_log(info.name)
        # A finished eval-set, or one still playing (Sam: publish results as they come in): its finished
        # games are in the log, each scored, and a game still playing has no sample yet. A failed or
        # stopped log is held, not published.
        solver, solver_params, thinking = agent_of(log) if log.samples else (None, None, None)
        if log.status not in ("success", "started") or not log.samples or solver == "command" or thinking == "off":
            # A failed or stopped log is held; scripted programs play without a model; Sam: never a
            # run with thinking off (their logs are kept, not published)
            if log.status == "success":
                write_json(path, row)
            else:
                path.unlink(missing_ok=True)
            continue
        if thinking is None:
            print(f"skipped {info.name}: its solver pinned no thinking level")
            path.unlink(missing_ok=True)
            continue
        catalog = catalog or load_catalog(price_source)
        samples = [s for s in log.samples if not s.error and s.scores]
        models = {canonical_model(log.eval.model)} | {canonical_model(e.model) for s in samples for e in s.events if e.event == "model" and e.model}
        prices = load_prices(catalog, models)
        for s in samples:
            run, evl, detail, grid = export_sample(log, info, resolved(s), prices, quests, items, out, solver, solver_params, thinking)
            seen = sorted({str(i) for changes in (detail["held"] or {}).values() for c in changes for k in HELD_TABLES for i in c.get(k, {})})
            for k, v in (("runs", run), ("evals", evl), ("grids", grid), ("seen", seen)):
                row[k].append(v)
        facts = model_facts(catalog, {r["model"] for r in row["runs"]})
        # A run's vendor is its model's maker, also for a model a router served
        for r in row["runs"]:
            r["vendor"] = (facts.get(r["model"]) or {}).get("maker") or r["vendor"]
        row["prices"] = {m: {k: v for k, v in p.items() if k != "tiers"} for m, p in prices.items()}
        row["models"] = facts
        row["providers"] = fetch_logos(catalog, {r["vendor"] for r in row["runs"] if r["vendor"]} | {f["provider"] for f in facts.values()}, out)
        # A log still playing changes as games finish: it is read again next time
        if log.status != "success":
            row["key"] = None
        write_json(path, row)


def aggregate(out: Path) -> None:
    """Writes index.json and evals/<id>.json from the rows (rows/*.json) and site/summarize.py's
    files beside them, in seconds. Standard library only, so it runs where the data is served."""
    items = json.loads(ITEMS.read_text()) if ITEMS.exists() else {}
    (out / "evals").mkdir(parents=True, exist_ok=True)
    runs, evals, grids, seen_items, prices, facts, providers = [], {}, {}, set(), {}, {}, {}
    for path in sorted((out / "rows").glob("*.json")):
        row = json.loads(path.read_text())
        prices.update(row["prices"])
        facts.update(row["models"])
        providers.update(row["providers"])
        for r, evl, grid, seen in zip(row["runs"], row["evals"], row["grids"], row["seen"]):
            if r["eval"] in grids and r["id"] in grids[r["eval"]]:
                continue
            r["screenshot"] = f"runs/{r['id']}.jpg" if (out / "runs" / f"{r['id']}.jpg").exists() else None
            seen_items.update(seen)
            runs.append(r)
            evals.setdefault(r["eval"], evl)
            grids.setdefault(r["eval"], {})[r["id"]] = grid
    runs.sort(key=lambda r: (r["eval"], r["model"], r["agent"], r["started"], r["epoch"]))
    add_told(out, runs, evals)
    for eval_id, by_run in grids.items():
        e = evals[eval_id]
        write_json(out / "evals" / f"{eval_id}.json", {
            "eval": eval_id,
            "ticks": grid_of(e["budget_ticks"], e["attempts"]),
            "path_every": EVAL_PATH_EVERY,
            "runs": by_run,
        })
    for f in (out / "evals").iterdir():
        if f.suffix == ".json" and f.name.split(".")[0] not in evals:  # and summarize.py's <id>.compare.json
            f.unlink()
    for r in runs:
        r["vendor"] = (facts.get(r["model"]) or {}).get("maker") or r["vendor"]
    facts = {m: f for m, f in facts.items() if any(r["model"] == m for r in runs)}
    shown = {r["vendor"] for r in runs if r["vendor"]} | {f["provider"] for f in facts.values()}
    write_json(out / "index.json", {
        "evals": sorted(evals.values(), key=lambda e: e["id"]),
        "runs": runs,
        "prices": prices,
        "models": facts,
        "providers": {k: v for k, v in sorted(providers.items()) if k in shown},
        # The items the runs held: name, store value, the item a note stands for, stack sprites
        "items": {i: items[i] for i in sorted(seen_items | {str(i) for g in grids.values() for r in g.values() for i in r["end"].get("items", {})}, key=int) if i in items},
    })
    print(f"{len(runs)} runs, {len(evals)} evals:", dict(Counter((r['eval'], r['model'], r['agent_name'], r['thinking']) for r in runs)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("log_dirs", nargs="*", help="log dirs to export; none: only rebuild the index and eval files from the rows")
    ap.add_argument("--prices", default="https://models.dev/api.json", help="models.dev's api.json: prices and who made each model")
    ap.add_argument("--out", default="site/public/data")
    a = ap.parse_args()
    if a.log_dirs:
        export_logs(a.log_dirs, a.prices, Path(a.out))
    aggregate(Path(a.out))
