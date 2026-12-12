// Keeps a data dir in step with what is published: each run package's bundle in the `site-runs`
// release (the ones its manifest.json lists, site/bundles.py) and the run summaries in the
// `summaries` release (told.tgz, site/summarize.py). It asks GitHub where each of those two files is
// now (a re-upload moves it), installs what changed, and rebuilds index.json and the eval files from
// the rows (site/export.py with no logs, in seconds). serve.ts only reads the data dir, so the site
// itself needs no network; this runs beside it with the same data dir:
//
//   SYNC_REPO=samcm/osrs-evals DATA=<data dir> EXPORT=site/export.py bun viewer/sync.ts [--once]
//
// --once checks once and exits (for a timer); without it, it checks every SYNC_SECONDS. What it has
// installed is in <DATA>/.sync/state.json; a bundle replaced or taken out of the manifest takes its
// files with it, unless another bundle has them too.
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'fs';
import { dirname, join, relative } from 'path';

const REPO = process.env.SYNC_REPO ?? 'samcm/osrs-evals';
const DATA = process.env.DATA ?? 'site/public/data';
const EXPORT = process.env.EXPORT ?? 'site/export.py';
const PYTHON = process.env.PYTHON ?? 'python3';
const EVERY = Number(process.env.SYNC_SECONDS ?? 15) * 1000;
const DIR = join(DATA, '.sync');
const STATE = join(DIR, 'state.json');

type Bundle = { asset: string; digest: string; size: number };
type State = { manifest?: string; told?: string; bundles: Record<string, { asset: string; files: string[] }> };

const url = (tag: string, asset: string) => `https://github.com/${REPO}/releases/download/${tag}/${encodeURIComponent(asset)}`;
const log = (msg: string) => console.log(`sync: ${msg}`);

function load(): State {
    try {
        return JSON.parse(readFileSync(STATE, 'utf8'));
    } catch {
        return { bundles: {} };
    }
}

function save(state: State) {
    writeFileSync(`${STATE}.tmp`, JSON.stringify(state));
    renameSync(`${STATE}.tmp`, STATE);
}

// Where a release asset's download leads now: the same until the asset is uploaded again
async function where(tag: string, asset: string): Promise<string | null> {
    const r = await fetch(url(tag, asset), { method: 'HEAD', redirect: 'manual' });
    return r.status === 302 ? new URL(r.headers.get('location')!).pathname : null;
}

async function download(tag: string, asset: string, to: string, digest?: string) {
    const r = await fetch(url(tag, asset));
    if (!r.ok) throw new Error(`${asset}: HTTP ${r.status}`);
    await Bun.write(to, r);
    if (digest) {
        const hash = new Bun.CryptoHasher('sha256');
        for await (const chunk of Bun.file(to).stream()) hash.update(chunk);
        if (`sha256:${hash.digest('hex')}` !== digest) throw new Error(`${asset}: digest mismatch`);
    }
}

function files(dir: string, out: string[] = []): string[] {
    for (const name of readdirSync(dir)) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) files(path, out);
        else out.push(path);
    }
    return out;
}

// Unpacks a tarball beside the data and moves each file into place, so the site never serves half a file
function install(tarball: string): string[] {
    const staging = join(DIR, 'staging');
    rmSync(staging, { recursive: true, force: true });
    mkdirSync(staging, { recursive: true });
    const tar = Bun.spawnSync(['tar', '-xzf', tarball, '-C', staging]);
    if (tar.exitCode !== 0) throw new Error(`${tarball}: ${tar.stderr.toString()}`);
    const out = files(staging).map((f) => relative(staging, f));
    for (const f of out) {
        mkdirSync(dirname(join(DATA, f)), { recursive: true });
        renameSync(join(staging, f), join(DATA, f));
    }
    rmSync(staging, { recursive: true, force: true });
    return out;
}

function remove(state: State, pkg: string, keep: string[] = []) {
    const others = new Set(Object.entries(state.bundles).flatMap(([p, b]) => (p === pkg ? keep : b.files)));
    for (const f of state.bundles[pkg]?.files ?? []) if (!others.has(f)) rmSync(join(DATA, f), { force: true });
}

let indexed = 0;
async function index() {
    const p = Bun.spawn([PYTHON, EXPORT, '--out', DATA], { stdout: 'pipe', stderr: 'pipe' });
    const [out, err, code] = await Promise.all([new Response(p.stdout).text(), new Response(p.stderr).text(), p.exited]);
    indexed = Date.now();
    log(code === 0 ? `index: ${out.trim().split('\n').pop()?.slice(0, 120)}` : `index failed: ${err.trim().split('\n').slice(-3).join(' | ')}`);
}

async function cycle() {
    const state = load();
    let changed = false;
    const manifestAt = await where('site-runs', 'manifest.json');
    if (manifestAt && manifestAt !== state.manifest) {
        await download('site-runs', 'manifest.json', join(DIR, 'manifest.json'));
        const manifest: Record<string, Bundle> = JSON.parse(readFileSync(join(DIR, 'manifest.json'), 'utf8')).bundles;
        for (const [pkg, b] of Object.entries(manifest)) {
            if (state.bundles[pkg]?.asset === b.asset) continue;
            const tarball = join(DIR, 'bundle.tgz');
            await download('site-runs', b.asset, tarball, b.digest);
            const got = install(tarball);
            rmSync(tarball, { force: true });
            remove(state, pkg, got);
            state.bundles[pkg] = { asset: b.asset, files: got };
            save(state);
            log(`installed ${b.asset} (${got.length} files)`);
            changed = true;
            // A first sync installs every bundle: show runs as they arrive
            if (Date.now() - indexed > 60_000) await index();
        }
        for (const pkg of Object.keys(state.bundles).filter((p) => !(p in manifest))) {
            remove(state, pkg);
            delete state.bundles[pkg];
            log(`removed ${pkg}`);
            changed = true;
        }
        state.manifest = manifestAt;
        save(state);
    }
    const toldAt = await where('summaries', 'told.tgz');
    if (toldAt && toldAt !== state.told) {
        await download('summaries', 'told.tgz', join(DIR, 'told.tgz'));
        install(join(DIR, 'told.tgz'));
        state.told = toldAt;
        save(state);
        log('installed told.tgz');
        changed = true;
    }
    if (changed || !existsSync(join(DATA, 'index.json'))) await index();
}

mkdirSync(DIR, { recursive: true });
if (process.argv.includes('--once')) {
    await cycle().catch((e) => {
        log(`failed: ${e}`);
        process.exit(1);
    });
} else {
    log(`${REPO} -> ${DATA}, every ${EVERY / 1000}s`);
    while (true) {
        await cycle().catch((e) => log(`failed: ${e}`));
        await Bun.sleep(EVERY);
    }
}
