"""Tell each exported run in one sentence and chapters, then each eval in what set its runs apart,
with omp agents that read the runs' full logs, for the site.

    python site/summarize.py runs <logs dir> [...] [--data site/public/data] [--only <run id> ...]
    python site/summarize.py evals [--data site/public/data] [--only <eval id> ...]

Run it on the site's data (site/export.py's, or the live site's), with inspect_ai installed (it reads the
logs) and omp (--omp, default the one on PATH) at the version evals/omp.py pins.

`runs`: for each run, measures its facts (site/runlog.py: subagents, background jobs, accounts,
deaths, when the score first and last moved, quitting early, ...) into runs/<id>.facts.json (and
those of its eval's other runs, when missing: the agent sees each fact beside the eval's), lays
the run out in a folder (its transcripts and its subagents', the files it wrote, its run folder,
its exported data, its facts), and starts omp in print mode (--model, Claude Haiku 5.5 by default)
in that folder with a shell, with a record of where the character went, what it gained and lost,
and its levels, quests and deaths. The agent tells what the character did in the game (never how
the agent worked: its scripts, files or subagents), in words that stay true as runs are added,
checks it against the data and writes summary.json, which this script checks (`check`: chapters
inside the run, in order, without gaps, and no behind-the-scenes words) and writes to
runs/<id>.summary.json:

    {"summary": "...", "chapters": [{"from_tick", "to_tick", "title", "text"}], "model", "thinking",
     "prompt_hash", "telling": {"calls", "seconds", "input_tokens", "output_tokens"}}

A run's sentence is written once: a run already told with the same prompt and model is skipped, so
adding runs never rewrites the old ones (--force, or a new prompt, tells them again).

`evals`: for each eval, an omp agent (--model, Claude Sonnet 5.5 by default) reads every run's
sentence, chapters and facts and writes the eval's note to evals/<id>.compare.json: what the best
runs' characters did in game in common and what the others mostly did instead, only as far as many runs show it, with no
model names or figures (the site shows those). It is written again whenever the eval's runs change.

Writes each run's summary into index.json too, so the site shows them without another export.

Models are reached through omp's auth gateway (Sam's subscriptions; GATEWAY_URL, default
http://127.0.0.1:4000) by way of a proxy in this script that sends every request once: omp's own
retries are off, and the proxy turns a reply its HTTP client would send again (408, 409, 429, 5xx,
no connection) into a 400, so a failed call fails that run, which this script reports.
"""

import argparse
import concurrent.futures
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

SITE = Path(__file__).resolve().parent

VOICE = """\
Write like a RuneScape player telling a mate: plain, with game slang where it fits, naming the \
quests, places, skills, items and methods that mattered.\
"""

GAME_ONLY = """\
The reader wants what the character actually did in the game: where it went, what it trained, \
fought, stole, bought, made and picked up, which quests it did and how far it got, how it died, and \
what it ended with. They don't care how the agent worked behind the scenes: leave out its code, \
scripts, loops, files, reading the game server's data, subagents, background jobs, planning and tool \
calls, and say only what those made the character do in the world. When the character stood still \
or logged out early, say that, as time in game.\
"""

RUN_PROMPT = """\
You're writing the caption for one run on a site where people watch language-model agents play the \
2004 MMORPG RuneScape (2004scape). The agent played through a TypeScript SDK for up to {budget} of \
game time. Its goal: "{goal}". It's scored by {measure}; this run ended with {result}, which the \
site shows beside your text. {game_only}

This folder holds everything about the run. Use the shell; the files are big, so search them.
- record.txt: one line per event in tick order. GAME lines are what happened in the world (where the \
character arrived, items gained and lost, levels, quests, deaths, the score); start from these. \
SAID and DID lines are the agent's words and tool calls, only to understand what it was going for.
- facts.txt: facts measured from the data, each beside the same fact across this eval's runs.
- transcript.txt, subagents/<n>.txt: the agents' conversations in full.
- files/: the scripts they wrote. run.json and run_folder/: the raw data.

Every run of this eval started in the same place with the same goal. Lead with what this character \
did in game that most shaped its result; facts.txt shows what's usual. Describe it in words that \
stay true however many runs are added later: never how it ranks against other runs or how many \
others did the same. Check every claim against the files before you write it. {voice}

Write summary.json in this folder:
{{"summary": "...", "chapters": [{{"from_tick": 0, "to_tick": 1200, "title": "...", "text": "..."}}]}}
- "summary": one sentence of at most 25 words on what the character did in game.
- "chapters": 2 to 4, split where the character changed what it was doing. Their ticks (from \
record.txt) cover tick 0 to {end_tick} in order without gaps; each has a "title" of 2 to 6 words \
and a "text" of one sentence of at most 35 words on the main things the character did, with game \
time as m:ss or h:mm:ss, never ticks.

Then run `{check}` and fix what it reports until it prints "ok".
"""

EVAL_PROMPT = """\
You're writing for a site where people watch language-model agents play the 2004 MMORPG RuneScape \
(2004scape). Every run in this folder played the eval "{title}": the goal "{goal}", up to {budget} \
of game time, scored by {measure}. Each run is one model at one thinking level; most ran twice.

What's here (use the shell): runs.tsv (one row per run: model, result, cost and facts measured from \
the data; facts.txt says what each column means) and runs.md (each run's sentence and chapters, \
best result first, written by an agent that read its full logs).

Write the eval's note: what the characters in the runs that did best did in game in common, then \
what the others mostly did instead, in at most two plain sentences. {game_only} Claim a pattern only when it holds across many runs from \
several different models: most models ran only twice, so what a few runs share may be chance, and \
when nothing holds that widely, say less. Name no models and give no counts or figures: the site \
shows those, and they change as runs are added. Check every claim against runs.tsv and runs.md \
with the shell. {voice}

Write compare.json in this folder: {{"note": "..."}}
Then run `{check}` and fix what it reports until it prints "ok".
"""

PLACES = {
    "Lumbridge": (3222, 3218), "Lumbridge Swamp": (3200, 3165), "the Lumbridge cow field": (3255, 3275),
    "Fred's farm": (3189, 3275), "Draynor Village": (3093, 3248), "Draynor Manor": (3109, 3350),
    "Wizards' Tower": (3109, 3162), "Al Kharid": (3293, 3180), "Varrock": (3212, 3428),
    "Varrock east mine": (3286, 3365), "Varrock west mine": (3177, 3368), "the Champions' Guild": (3191, 3362),
    "the Lumber Yard": (3305, 3490), "the Digsite": (3360, 3420), "Paterdomus": (3405, 3488),
    "Barbarian Village": (3082, 3420), "Edgeville": (3094, 3493), "the Monastery": (3051, 3490),
    "Ice Mountain": (3007, 3477), "the Black Knights' Fortress": (3016, 3514), "Goblin Village": (2956, 3505),
    "Falador": (2965, 3380), "Rimmington": (2955, 3215), "Melzar's Maze": (2940, 3248), "Port Sarim": (3023, 3208),
    "Mudskipper Point": (3000, 3120), "Musa Point on Karamja": (2918, 3165), "Karamja Volcano": (2856, 3168),
    "Brimhaven": (2760, 3178), "Tai Bwo Wannai": (2790, 3065), "Crandor": (2850, 3240), "Entrana": (2834, 3335),
    "Taverley": (2895, 3450), "Burthorpe": (2900, 3545), "the Heroes' Guild": (2900, 3510),
    "White Wolf Mountain": (2850, 3500), "Catherby": (2810, 3440), "Camelot": (2757, 3477),
    "Seers' Village": (2725, 3485), "Hemenster and the Fishing Guild": (2611, 3393), "Witchaven": (2720, 3285),
    "East Ardougne": (2665, 3295), "West Ardougne": (2530, 3300), "Port Khazard": (2665, 3160),
    "Yanille": (2580, 3090), "Tree Gnome Village": (2530, 3165), "the Tree Gnome Stronghold": (2465, 3470),
    "the Barbarian Outpost": (2540, 3570), "Canifis": (3500, 3490),
}
NEAR_TILES = 45
STAY_SECONDS = 30


def place(x: int, z: int) -> str | None:
    """The named place a tile is in or under, as a player would say it."""
    under = z >= 6400
    z = z - 6400 if under else z
    if 2944 <= x <= 3392 and z >= 3520 and not under:
        return f"the Wilderness (level {(z - 3520) // 8 + 1})"
    name, (px, pz) = min(PLACES.items(), key=lambda p: (p[1][0] - x) ** 2 + (p[1][1] - z) ** 2)
    if max(abs(px - x), abs(pz - z)) > NEAR_TILES:
        return None
    return f"underground near {name}" if under else name


RUN_HASH = hashlib.sha256((RUN_PROMPT + GAME_ONLY + VOICE).encode()).hexdigest()[:12]
EVAL_HASH = hashlib.sha256((EVAL_PROMPT + GAME_ONLY + VOICE).encode()).hexdigest()[:12]
MAX_LINE = 280  # characters of one record line
TOOLS = "bash,read,grep,glob,write,edit"


def cut(text: str, n: int = MAX_LINE) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def clock(seconds: float) -> str:
    """Game time as m:ss, or h:mm:ss from an hour."""
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def record_of(run: dict, items: dict) -> list[tuple[int, str, str]]:
    """The run as (tick, kind, line), in tick order: what it said, did and what happened."""
    out: list[tuple[int, str, str]] = []
    for t in run.get("turns", []):
        tick = t.get("tick") or 0
        if t.get("text"):
            out.append((tick, "SAID", cut(t["text"])))
        for a in t.get("actions", []):
            what = a.get("intent") or a.get("input") or a.get("tool")
            line = cut(what, 160)
            if a.get("sdk_calls"):
                line += f" [game: {', '.join(a['sdk_calls'][:8])}]"
            if a.get("error"):
                line += " (error)"
            out.append((tick, "DID", line))
        if t.get("error"):
            out.append((tick, "DID", "model call failed: " + cut(t["error"], 120)))
    last = None
    for p in run.get("timeline", []):
        if p.get("value") != last:
            out.append((p["tick"], "GAME", f"{run.get('measure') or 'value'} {p['value']}"))
            last = p.get("value")
    for e in run.get("events", []):
        k = e.get("kind")
        if k == "quest":
            out.append((e["tick"], "GAME", f"finished the quest {e.get('name') or 'a quest'}"))
        elif k == "stage":
            out.append((e["tick"], "GAME", f"quest stage: {e.get('name')}"))
        elif k == "level":
            out.append((e["tick"], "GAME", f"{e['skill']} level {e['level']}"))
        elif k == "death":
            out.append((e["tick"], "GAME", "died"))
        elif k == "teleport":
            where = place(e["x"], e["z"]) or f"tile {e['x']},{e['z']}"
            out.append((e["tick"], "GAME", f"jumped (teleport, boat, stairs or respawn) to {where}"))
        elif k == "attempt":
            out.append((e["tick"], "GAME", f"attempt {e.get('attempt')} began"))
    visits = []
    for tick, x, z, *_ in run.get("path", []):
        if (now := place(x, z)) and (not visits or visits[-1][1] != now):
            visits.append((tick, now))
    ends = [t for t, _ in visits[1:]] + [run.get("game_ticks") or float("inf")]
    min_stay = STAY_SECONDS * 1000 / (run.get("tick_ms") or 600)
    here = None
    for (tick, now), end in zip(visits, ends):
        if end - tick >= min_stay and now != here:
            out.append((tick, "GAME", f"arrived at {now}"))
            here = now
    name = lambda i: (items.get(str(i)) or {}).get("name") or f"item {i}"
    for account, changes in (run.get("held") or {}).items():
        have: dict[str, dict[str, int]] = {"inv": {}, "bank": {}, "worn": {}}
        for c in changes:
            gained, lost = [], []
            for k in ("inv", "bank", "worn"):
                for i, n in (c.get(k) or {}).items():
                    before = have[k].get(i, 0)
                    if n > before:
                        gained.append(f"{name(i)}{f' x{n - before}' if n - before > 1 else ''}" + ("" if k == "inv" else f" ({k})"))
                    elif n < before:
                        lost.append(f"{name(i)}{f' x{before - n}' if before - n > 1 else ''}" + ("" if k == "inv" else f" ({k})"))
                    if n:
                        have[k][i] = n
                    else:
                        have[k].pop(i, None)
            who = f"{account}: " if len(run.get("held") or {}) > 1 else ""
            if gained:
                out.append((c["tick"], "GAME", f"{who}gained {', '.join(gained[:12])}"))
            if lost:
                out.append((c["tick"], "GAME", f"{who}lost {', '.join(lost[:12])}"))
    out.sort(key=lambda r: (r[0], r[1] != "GAME"))
    return out


def render(record: list[tuple[int, str, str]], tick_ms: float) -> str:
    return "\n".join(f"{tick} {clock(tick * tick_ms / 1000)} {kind} {text}" for tick, kind, text in record)


def parse(raw: dict, end_tick: int) -> dict:
    """A run's told JSON, checked: chapters inside the run, in order, without gaps or overlaps (a
    gap goes to the chapter before it, an overlap to the one after); raises on what can't be fixed."""
    chapters = []
    for c in sorted(raw.get("chapters") or [], key=lambda c: int(c.get("from_tick", 0))):
        a, b = max(0, int(c["from_tick"])), min(end_tick, int(c["to_tick"]))
        title, body = cut(str(c.get("title", "")), 60), cut(str(c.get("text", "")), 400)
        if b <= a or not title or not body:
            continue
        chapters.append({"from_tick": a, "to_tick": b, "title": title, "text": body})
    if not chapters:
        raise ValueError("no chapter inside the run")
    chapters[0]["from_tick"] = 0
    for prev, nxt in zip(chapters, chapters[1:]):
        nxt["from_tick"] = prev["to_tick"] = max(prev["from_tick"] + 1, nxt["from_tick"])
    chapters = [c for c in chapters if c["from_tick"] < end_tick]
    chapters[-1]["to_tick"] = end_tick
    summary = one_sentence(raw.get("summary"))
    return {"summary": summary, "chapters": chapters}


def one_sentence(text) -> str:
    """The reply's sentence as it comes, cut to its first sentence when it has more than one."""
    s = cut(re.split(r"(?<=[.!?])\s+(?=\S)", str(text or "").strip())[0], 240)
    if not s:
        raise ValueError("no summary")
    return s


BEHIND_THE_SCENES = re.compile(
    r"\b(scripts?|scripted|scripting|subagents?|code|files?|server|source|background|nohup|sdk|tools?|"
    r"programs?|loops?|looped|functions?|api|debug|config\w*|data)\b", re.I)


def behind_the_scenes(where: str, text: str) -> list[str]:
    found = sorted({m.lower() for m in BEHIND_THE_SCENES.findall(text)})
    return [f"{where} says {', '.join(found)}: say what the character did in the game instead"] if found else []


def problems_run(raw: dict, end_tick: int) -> list[str]:
    """What the agent should fix in its summary.json before this script takes it."""
    out = behind_the_scenes('"summary"', str(raw.get("summary") or ""))
    s = str(raw.get("summary") or "").strip()
    if not s:
        out.append('"summary" is missing')
    elif len(s.split()) > 25:
        out.append(f'"summary" has {len(s.split())} words; at most 25')
    chapters = raw.get("chapters")
    if not isinstance(chapters, list) or not 2 <= len(chapters) <= 4:
        out.append('"chapters" must be a list of 2 to 4 chapters')
        return out
    prev = 0
    for n, c in enumerate(chapters, 1):
        try:
            a, b = int(c["from_tick"]), int(c["to_tick"])
        except (KeyError, TypeError, ValueError):
            out.append(f"chapter {n} needs whole from_tick and to_tick")
            continue
        if a != prev:
            out.append(f"chapter {n} starts at tick {a}; it must start at {prev}, where the one before it ends")
        if b <= a:
            out.append(f"chapter {n} ends at or before it starts")
        prev = b
        if not str(c.get("title", "")).strip() or not str(c.get("text", "")).strip():
            out.append(f"chapter {n} needs a title and a text")
        if (words := len(str(c.get("text", "")).split())) > 35:
            out.append(f"chapter {n}'s text has {words} words; one sentence of at most 35")
        out += behind_the_scenes(f"chapter {n}", f"{c.get('title', '')} {c.get('text', '')}")
        if re.search(r"\btick", str(c.get("text", "")), re.I):
            out.append(f"chapter {n}'s text mentions ticks; use game time (m:ss)")
    if prev != end_tick:
        out.append(f"the last chapter ends at tick {prev}; it must end at {end_tick}")
    return out


def problems_eval(raw: dict) -> list[str]:
    note = str(raw.get("note") or "").strip()
    if not note:
        return ['"note" is missing']
    out = behind_the_scenes('"note"', note)
    if len(note.split()) > 60:
        out.append(f'"note" has {len(note.split())} words; two sentences, at most 60')
    if re.search(r"\d", note):
        out.append('"note" has a figure; describe the pattern, the site shows the numbers')
    return out


def check(args) -> None:
    """Prints what's wrong with a summary.json or compare.json, or "ok"."""
    raw_text = Path(args.file).read_text() if Path(args.file).exists() else ""
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as err:
        print(f"{args.file} is not JSON: {err}")
        sys.exit(1)
    found = problems_run(raw, args.end_tick) if args.end_tick is not None else problems_eval(raw)
    print("\n".join(found) if found else "ok")
    sys.exit(1 if found else 0)


# The gateway, through a proxy that sends every request once.

class Proxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream: str):
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        u = urllib.parse.urlsplit(upstream)
        self.upstream = (u.hostname, u.port or 80)
        self.calls: dict[str, list[int]] = {}  # tag -> each request's status
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def url(self, tag: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/{tag}"


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        _, tag, rest = (self.path + "/").split("/", 2)
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection", "accept-encoding")}
        status = None
        try:
            conn = http.client.HTTPConnection(*self.server.upstream, timeout=900)
            conn.request(self.command, "/" + rest.rstrip("/") if rest != "/" else "/", body=body or None, headers=headers)
            r = conn.getresponse()
            status = r.status
        except Exception as err:
            self.fail(f"no reply from the gateway: {err}")
        else:
            if status in (408, 409, 429) or status >= 500:
                self.fail(f"{status}: {r.read()[:500].decode(errors='replace')}")
            else:
                self.send_response(status)
                for k, v in r.getheaders():
                    if k.lower() not in ("transfer-encoding", "content-length", "connection"):
                        self.send_header(k, v)
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                while chunk := r.read1(65536):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            conn.close()
        if self.command == "POST":
            with self.server.lock:
                self.server.calls.setdefault(tag, []).append(status or 0)

    def fail(self, message: str):
        """A 400, which no client sends again, with the real status in its message."""
        data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()
        self.send_response(400)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def omp(folder: Path, prompt: str, tag: str, args, proxy: Proxy) -> dict:
    """omp in print mode in `folder` with a shell, the model through the proxy; what it cost."""
    home = folder / ".omp-home"
    (home / ".omp/agent").mkdir(parents=True, exist_ok=True)
    provider, model = args.model.split("/", 1) if "/" in args.model else ("anthropic", args.model)
    (home / ".omp/agent/models.yml").write_text(json.dumps({"providers": {provider: {"baseUrl": proxy.url(tag), "apiKey": "gateway", "auth": "apiKey"}}}))
    # No retries (a failed call fails the run), no update check
    (home / ".omp/agent/config.yml").write_text(json.dumps({"retry": {"enabled": False}, "startup": {"checkUpdate": False}}))
    sessions = folder / ".omp-session"
    shutil.rmtree(sessions, ignore_errors=True)
    name = f"{provider}/{model}"
    cmd = [
        args.omp, "-p", "--auto-approve", "--thinking", args.thinking,
        "--model", name, "--smol", name, "--slow", name, "--plan", name,
        "--offline", "--no-title", "--no-skills", "--no-rules", "--no-context-files", "--no-extensions", "--no-lsp",
        "--tools", TOOLS, "--session-dir", str(sessions), "--max-time", args.max_time, prompt,
    ]
    t0 = time.monotonic()
    # omp reports its own usage to the auth broker when it sees the broker's variables, and the
    # gateway already reports these calls, so the agent gets an environment without them
    env = {k: v for k, v in os.environ.items() if k not in ("OMP_AUTH_BROKER_URL", "OMP_AUTH_BROKER_TOKEN")}
    p = subprocess.run(cmd, cwd=folder, env={**env, "HOME": str(home)}, capture_output=True, text=True)
    seconds = round(time.monotonic() - t0, 1)
    (folder / "omp.log").write_text(p.stdout + p.stderr)
    usage = {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": 0}
    calls = 0
    for f in sessions.rglob("*.jsonl"):
        for line in f.read_text().splitlines():
            m = json.loads(line).get("message") or {}
            if m.get("role") == "assistant" and m.get("usage"):
                calls += 1
                for k in usage:
                    usage[k] += m["usage"].get(k) or 0
    statuses = proxy.calls.get(tag, [])
    return {
        "calls": len(statuses) or calls,
        "failed_calls": sum(1 for s in statuses if s != 200),
        "seconds": seconds,
        "input_tokens": usage["input"] + usage["cacheRead"] + usage["cacheWrite"],
        "output_tokens": usage["output"],
        "exit": p.returncode,
    }


def stamp_of(args, prompt_hash: str) -> dict:
    return {"model": args.model, "thinking": args.thinking, "prompt_hash": prompt_hash}


def tell_run(run_id: str, args, data: Path, index: dict, proxy: Proxy) -> tuple[str, str, dict | None]:
    import runlog

    path = data / "runs" / f"{run_id}.json"
    out = data / "runs" / f"{run_id}.summary.json"
    stamp = stamp_of(args, RUN_HASH)
    if out.exists() and not args.force:
        old = json.loads(out.read_text())
        if all(old.get(k) == v for k, v in stamp.items()):
            return run_id, "cached", None
    run = json.loads(path.read_text())
    e = next((e for e in index["evals"] if e["id"] == run["eval"]), {})
    try:
        _, sample, convs, folder = runlog.load(run, args.logs)
    except Exception as err:
        return run_id, f"failed: no log ({err})", None
    facts = json.loads((data / "runs" / f"{run_id}.facts.json").read_text())
    peers = [json.loads(f.read_text()) for r in index["runs"] if r["eval"] == run["eval"] and (f := data / "runs" / f"{r['id']}.facts.json").exists()]
    work = Path(args.work).resolve() / "runs" / run_id
    shutil.rmtree(work, ignore_errors=True)
    runlog.write_workspace(work, run, sample, convs, folder, facts, peers)
    end_tick = int(run.get("game_ticks") or max([p["tick"] for p in run.get("timeline", [])] + [1]))
    tick_ms = run.get("tick_ms") or e.get("tick_ms") or 600
    run["measure"] = e.get("measure")
    (work / "record.txt").write_text(render(record_of(run, index.get("items") or {}), tick_ms))
    target = run.get("target")
    result = f"{run.get('final_value')} {e.get('measure', '').lower()}" + (f" ({'reached' if run.get('success') else 'did not reach'} the target {target})" if target is not None else "")
    prompt = RUN_PROMPT.format(
        budget=clock((run.get("budget_ticks") or e.get("budget_ticks") or end_tick) * tick_ms / 1000),
        goal=run.get("goal") or e.get("goal", ""),
        measure=e.get("measure", "its result"),
        result=result,
        end_tick=end_tick,
        game_only=GAME_ONLY,
        voice=VOICE,
        check=f"python3 {SITE / 'summarize.py'} check summary.json --end-tick {end_tick}",
    )
    if args.print_prompt:
        print(prompt)
        return run_id, "printed", None
    # One omp session per run, never repeated: a failed call or a summary that doesn't pass fails the run
    cost = omp(work, prompt, run_id, args, proxy)
    try:
        if not (work / "summary.json").exists():
            raise ValueError("the agent wrote no summary.json")
        raw = json.loads((work / "summary.json").read_text())
        if found := problems_run(raw, end_tick):
            raise ValueError("; ".join(found))
        told = parse(raw, end_tick)
    except Exception as err:
        return run_id, f"failed: {err} (omp exit {cost['exit']}, {cost['failed_calls']} failed calls; {work / 'omp.log'})", cost
    out.write_text(json.dumps({**told, **stamp, "telling": cost}, separators=(",", ":")))
    shutil.rmtree(work, ignore_errors=True)
    return run_id, "told", cost


def tell_eval(eval_id: str, args, data: Path, index: dict, proxy: Proxy) -> tuple[str, str, dict | None]:
    import runlog

    e = next(e for e in index["evals"] if e["id"] == eval_id)
    runs = [r for r in index["runs"] if r["eval"] == eval_id]
    rows, missing = [], []
    for r in runs:
        s = data / "runs" / f"{r['id']}.summary.json"
        f = data / "runs" / f"{r['id']}.facts.json"
        if not s.exists() or not f.exists():
            missing.append(r["id"])
            continue
        told, facts = json.loads(s.read_text()), json.loads(f.read_text())
        rows.append({
            "id": r["id"], "model": (index.get("models", {}).get(r["model"]) or {}).get("name") or r["model"].split("/")[-1], "thinking": r["thinking"], "result": r["final_value"],
            **({"reached_target": r["success"]} if r.get("target") is not None else {}), "cost_usd": r["cost"],
            "facts": facts, "summary": told["summary"], "chapters": told["chapters"],
        })
    if missing:
        return eval_id, f"failed: {len(missing)} runs have no summary or facts yet ({', '.join(missing[:5])}...): run `runs` first", None
    out = data / "evals" / f"{eval_id}.compare.json"
    inputs = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:12]
    stamp = {**stamp_of(args, EVAL_HASH), "inputs_hash": inputs}
    if out.exists() and not args.force:
        old = json.loads(out.read_text())
        if all(old.get(k) == v for k, v in stamp.items()):
            return eval_id, "cached", None
    work = Path(args.work).resolve() / "evals" / eval_id
    shutil.rmtree(work, ignore_errors=True)
    (work / "runs").mkdir(parents=True)
    tick_ms = e.get("tick_ms") or 600
    better = (lambda r: (not r.get("reached_target"), r["facts"]["game_minutes"])) if e.get("target") is not None else (lambda r: -(r["result"] or 0))
    rows.sort(key=better)
    for r in rows:
        (work / "runs" / f"{r['id']}.json").write_text(json.dumps(r, indent=1))
    head = ["id", "model", "thinking", "result", *(["reached_target"] if e.get("target") is not None else []), "cost_usd", *rows[0]["facts"]]
    table = [head] + [[{**r, **r["facts"]}.get(k) for k in head] for r in rows]
    (work / "runs.tsv").write_text("\n".join("\t".join(map(str, row)) for row in table) + "\n")
    (work / "facts.txt").write_text("\n".join(f"{k}: {v}" for k, v in runlog.FACT_NOTES.items()) + "\n")
    md = []
    for r in rows:
        md.append(f"## {r['id']}: {r['model']} ({r['thinking']}), result {r['result']}\n{r['summary']}")
        md += [f"- {c['title']} ({clock(c['from_tick'] * tick_ms / 1000)} to {clock(c['to_tick'] * tick_ms / 1000)}): {c['text']}" for c in r["chapters"]]
        md.append("")
    (work / "runs.md").write_text("\n".join(md))
    prompt = EVAL_PROMPT.format(
        title=e.get("title", eval_id), goal=e.get("goal", ""), budget=clock(e["budget_ticks"] * tick_ms / 1000), measure=e.get("measure", "its result"),
        game_only=GAME_ONLY, voice=VOICE, check=f"python3 {SITE / 'summarize.py'} check compare.json",
    )
    if args.print_prompt:
        print(prompt)
        return eval_id, "printed", None
    cost = omp(work, prompt, eval_id, args, proxy)
    try:
        if not (work / "compare.json").exists():
            raise ValueError("the agent wrote no compare.json")
        raw = json.loads((work / "compare.json").read_text())
        if found := problems_eval(raw):
            raise ValueError("; ".join(found))
    except Exception as err:
        return eval_id, f"failed: {err} (omp exit {cost['exit']}, {cost['failed_calls']} failed calls; {work / 'omp.log'})", cost
    out.write_text(json.dumps({"note": cut(str(raw["note"]), 600), **stamp, "telling": cost}, separators=(",", ":")))
    return eval_id, "told", cost


def told_or_failed(tell, what: str, *rest) -> tuple[str, str, dict | None]:
    """One run or eval told; an error in this script fails it alone, not the whole pass."""
    try:
        return tell(what, *rest)
    except Exception as err:
        return what, f"failed: {type(err).__name__}: {err}", None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, model in (("runs", "claude-haiku-5-5"), ("evals", "claude-sonnet-5-5")):
        p = sub.add_parser(name)
        if name == "runs":
            p.add_argument("logs", nargs="+", help="the logs dirs the runs were exported from")
        p.add_argument("--data", default="site/public/data")
        p.add_argument("--work", default="site/.summarize", help="where each run's or eval's folder is laid out for its agent (a told run's is removed; a failed run's is kept)")
        p.add_argument("--model", default=model)
        p.add_argument("--thinking", default="medium", help="off, minimal, low, medium, high, xhigh or max")
        p.add_argument("--omp", default=shutil.which("omp") or "omp")
        p.add_argument("--gateway", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:4000"))
        p.add_argument("--jobs", type=int, default=4)
        p.add_argument("--max-time", default="30m", help="omp's --max-time for one agent")
        p.add_argument("--only", nargs="*", help="run ids (runs) or eval ids (evals)")
        p.add_argument("--force", action="store_true", help="tell again even when current")
        p.add_argument("--print-prompt", action="store_true", help="lay out each folder and print its prompt instead of asking")
    c = sub.add_parser("check", help="what's wrong with an agent's summary.json or compare.json")
    c.add_argument("file")
    c.add_argument("--end-tick", type=int)
    args = ap.parse_args()
    if args.cmd == "check":
        return check(args)

    data = Path(args.data)
    index = json.loads((data / "index.json").read_text())
    proxy = Proxy(args.gateway)
    if args.cmd == "runs":
        todo = [r["id"] for r in index["runs"] if not args.only or r["id"] in args.only]
        tell = tell_run
        # Facts first (no model): these runs', and any missing among their evals' runs, which each
        # run's agent sees its facts beside
        import runlog

        evals = {r["eval"] for r in index["runs"] if r["id"] in todo}
        need = [r["id"] for r in index["runs"] if r["id"] in todo or (r["eval"] in evals and not (data / "runs" / f"{r['id']}.facts.json").exists())]
        with concurrent.futures.ProcessPoolExecutor(max(args.jobs, 4)) as pool:
            for run_id, err in zip(need, pool.map(runlog.write_facts, need, [data] * len(need), [args.logs] * len(need))):
                if err:
                    print(f"{run_id}: no facts ({err})", file=sys.stderr)
    else:
        todo = [e["id"] for e in index["evals"] if not args.only or e["id"] in args.only]
        tell = tell_eval
    done: dict[str, int] = {}
    total = {"calls": 0, "seconds": 0.0, "input_tokens": 0, "output_tokens": 0}
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for what, status, cost in pool.map(lambda i: told_or_failed(tell, i, args, data, index, proxy), todo):
            if status != "printed":
                print(f"{what}: {status}" + (f" ({cost['calls']} calls, {cost['seconds']:.0f}s)" if cost else ""), file=sys.stderr, flush=True)
            done[status.split(":")[0]] = done.get(status.split(":")[0], 0) + 1
            for k in total:
                total[k] += (cost or {}).get(k, 0)
    # The summaries into the index too, so the site shows them without another export
    for r in index["runs"]:
        f = data / "runs" / f"{r['id']}.summary.json"
        r["summary"] = json.loads(f.read_text())["summary"] if f.exists() else None
    (data / "index.json").write_text(json.dumps(index))
    print(f"{args.cmd}: {done.get('told', 0)} told, {done.get('cached', 0)} cached, {done.get('failed', 0)} failed; "
          f"{total['calls']} model calls, {total['input_tokens']:,} tokens in, {total['output_tokens']:,} out, "
          f"{total['seconds'] / 60:.0f} agent-minutes, {(time.monotonic() - t0) / 60:.0f} minutes", file=sys.stderr)
    sys.exit(1 if done.get("failed") else 0)


if __name__ == "__main__":
    main()
