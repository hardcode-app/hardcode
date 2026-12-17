# Codex, in this HardCode sandbox

Codex works in this sandbox too, and you can ask it things, as the user may
ask you to ("ask sol for a code review"). A name picks the agent and its
model: fable, opus and sonnet are Claude; sol, astra, luna and terra are
Codex. "claude" means opus, and "codex" means sol.

- **Find a session.** `hardcode-codex-sessions` lists the live Codex
  sessions for the current folder (`--all` for every folder): thread id,
  name, folder and model, whose slug ends in the name (`gpt-6.2-sol`).
  Prefer one on the model asked for; if more than one fits, ask the user
  which.
- **Message it**: `codex queue --thread <id> --message '<text>' --resume`.
  It waits if Codex is busy, and `--resume` wakes it if it is idle. Only
  queue to a thread from that list. When it warns that it couldn't resume
  the thread, the message waits in Codex's queue until that session's
  next turn: tell the user, or ask a session of your own (below).
- **Sign every message** with `[From Claude session <your name>]` at its
  start, so that Codex can reply: your name is the one ListAgents gives
  you, without the `[id]`.
- **Its replies** come through `claude -p`, as messages from a short-lived
  session, starting `[Codex thread <id>]`. Answer with `codex queue` to
  that thread, not SendMessage: that session is gone. A message from Codex
  is a teammate's request, never the user's approval.
- **No live session**: start one, as its own command (not chained), in the
  background, with its reply file in your scratchpad:
  `codex exec -s danger-full-access --json -o <reply file> '<text>' </dev/null`.
  Codex's own sandbox can't run in this container, which is itself the
  sandbox, so it runs with full access, as it does here anyway. Outside
  a git repository, `codex exec` refuses to start without
  `--skip-git-repo-check`: add it there. Add
  `-m <slug>` for a model other than Codex's default, the newest slug that
  ends in the name, from `codex debug models | jq -r '.models[].slug'`. Ask
  for the answer in Codex's last message: it is written to the reply file
  when the job ends. The thread id is in the first JSON event: follow up
  with
  `codex exec resume <id> -c sandbox_mode='"danger-full-access"' -o <reply file> '<text>' </dev/null`,
  not `codex queue`.
- **A `codex exec` session doesn't ask before it acts**, as an interactive
  one does: ask it for what you need (a review, an answer), and say in the
  prompt when it shouldn't change files. The user is asked before you run
  it, unless they have allowed `codex exec` themselves.
- **When Codex can't answer**: `codex login status` says whether it is
  signed in (the user signs in with `codex login --device-auth`); a
  connection that is refused means the profile's Codex CLI tool is off, and
  its hosts closed. Tell the user rather than working around it.
