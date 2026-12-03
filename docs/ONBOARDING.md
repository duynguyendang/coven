# Onboarding: a new repository, step by step

Follow the steps in order. Each has a check. Details live in the README ("Using Coven on another repository") and `docs/ADD.md`.

## Checklist

1. **Cloud and token.** Have a Coven cloud URL and an ingest token (a local cloud: `make cloud`, URL `http://127.0.0.1:8787`, token `dev`). Check: open `<url>/#token=<token>`.
   - Cloudflare Worker cloud: authenticate wrangler with `CLOUDFLARE_API_TOKEN` (Workers Scripts edit, Durable Objects) plus `CLOUDFLARE_ACCOUNT_ID`, or with `npx wrangler login`. Run `make deploy-cloudflare`, then `cd server/worker && npx wrangler secret put COVEN_TOKENS` to set the password. Until the secret exists the API answers 503. A placeholder page at the URL means nothing is deployed there. Details: `infra/README.md`.
2. **Log in once per machine.** `coven login --cloud-url <url> --token <token>`.
3. **Start the machine relay.** `coven relay up --machine`. One relay serves every repo on the machine.
4. **Connect the repo.** From the repo root: `coven init --merge-check 'pytest -q'`.
   - The project name is the folder name; `--project NAME` chooses another.
   - `--telemetry-only` installs the hooks and the link only. It skips the witches, flow recipe and skill. Use it when you want to watch Kiro sessions but not run a host.
   - Without `--merge-check` and without a `make verify` target, a host will not merge.
   - `coven init` lists every file it wrote and never overwrites.
5. **Commit the witches to the base branch.** Commit `.kiro/agents/`, the flow recipe and `.kiro/skills/coven`. A host builds in worktrees of the base branch, so it needs them there. Do not commit the machine-specific hook commands unless you used `--portable`.
6. **Restart kiro-cli.** Hooks load at session start. If a session prints `coven: not found`, run `make hooks` in a Coven checkout, or re-run `coven init --portable` with `coven` on PATH.
7. **Run `coven doctor`.** Fix every line it flags; each failing check names its fix. Expect: relay running, token present, `health: 200`, hooks installed, and (for a host) `kiro-cli` on PATH, git base branch and remote, installed witches.
8. **Write a first task.** In `.kiro/specs/<spec>/tasks.md`:

   ```markdown
   - [ ] 1. Add a health route
     - _Agent:_ green-witch
     - _Paths:_ `src/health.py`, `tests/test_health.py`
     - _Verify:_ `python3 -m pytest tests/test_health.py -q`
   ```

   - `_Agent:_` names the witch that takes the task.
   - `_Paths:_` are the only files she may write. A write elsewhere is rejected.
   - `_Verify:_` is the command the host runs to prove the task. Only a person adds or changes it.
   - Commit the file on the base branch.
9. **Run a host.** `./run-host.sh --root <path-to-repo>`. One host per repository. A real run spends Kiro credits.
10. **Watch the board.** Open the dashboard. The task moves from ready to claimed to review. Read the diff, then accept and merge, or reject with a note.

## Optional rehearsal (no credits)

Try the flow before you point it at a real repo, in a Coven checkout:

```bash
make cloud       # terminal 1: local cloud on :8787, token dev
make seed        # terminal 2: demo events and board tasks
make test-e2e    # a real cloud and a real host with a fake kiro-cli
```

## When nothing shows on the dashboard

Run `coven doctor` first. Check that the relay is up, that the project link and token match the cloud, and that kiro-cli was restarted after `coven init`.
