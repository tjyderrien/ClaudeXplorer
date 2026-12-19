# Claude Explorer

Find, triage and dispatch [Claude Code](https://claude.com/claude-code) work across all your machines.
Works with [OpenCode](https://opencode.ai) sessions too.

**Start everything on the run. Run all the code in the cloud. Deliver everything on the ground.**

Starting is easy. Fifty sessions later, half of them are still up in the air. If you multitask by nature, or
live with ADHD, you know the feeling. Other dashboards watch your agents. Claude Explorer helps you land them.

- **Everything in sight:** every Claude Code and OpenCode session on every machine, in one list.
- **Sorted by your next move:** run a command, push git, answer, restart, wait or close.
- **Hand it off:** `dispatch` gives Todoist tasks labelled `@claude` to unattended agents on free machines
  and Claude accounts, and posts their reports back as comments.
- **Count what lands:** `todo` turns pending sessions into Todoist tasks and scores every one you finish,
  with levels and a streak.
- **One topic, one conversation:** `export` finds the claude.ai conversations you started about the same thing,
  and merges them into one file to go on from.
- **Move before maintenance:** `move` carries sessions, and the folders they work in, to another host.

One Python file, standard library only. Hosts are found with Tailscale (or named with `--hosts`) and read
over SSH by piping a small script to `python3 -`: nothing is installed or left behind on them.

## Quick start

Requirements: Python 3.9+ on every machine, key-based `ssh <host>` that doesn't prompt, and optionally
[Tailscale](https://tailscale.com) to discover hosts. `todo` and `dispatch` also need a
[Todoist](https://todoist.com) API token.

```sh
git clone https://github.com/tjyderrien/ClaudeXplorer.git
cd ClaudeXplorer
ln -s "$PWD/claude_explorer.py" ~/.local/bin/claude-explorer

claude-explorer                      # open sessions of the last 60 days, grouped by what to do
claude-explorer --hosts asus,gpu-1   # only these hosts, no Tailscale needed
```

## Commands

| Command                    | What it does                                                                  |
|----------------------------|-------------------------------------------------------------------------------|
| `claude-explorer`          | Triage: sessions on every host, grouped by what you have to do to finish them |
| `claude-explorer todo`     | Sync pending sessions into Todoist; points, levels and streak                 |
| `claude-explorer dispatch` | Start Claude Code agents for Todoist tasks labelled `@claude`, post reports   |
| `claude-explorer move`     | Copy sessions and their folders to another host, after asking                 |
| `claude-explorer export`   | claude.ai conversations grouped by topic, from its data export                |
| `claude-explorer videos`   | Gather terminal screen recordings from every host into one folder             |
| `claude-explorer web`      | The triage in a web browser: answer sessions, show or reopen their terminal   |

Every command takes `--help`; `todo`, `dispatch`, `move` and `videos` take `--dry-run`.

OpenCode sessions are picked up automatically by the triage, `todo` and `move`. `dispatch` starts Claude Code
agents only.

## Documentation

- [USAGE.md](USAGE.md): every command and option, configuration (`~/.config/claude-explorer.json`),
  running from cron, several Claude accounts, the restricted shell for agents.
- [TODO.md](TODO.md): working with Todoist, and how to write tasks for agents.

## Limits

- Grouping relies on keywords in each session's last reply, so a few sessions land in the wrong group.
- Offline machines and Windows machines are skipped.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md). Free for personal use and for charitable, educational, public
research and government organizations. Any commercial use, including inside a company, needs a commercial
license: contact the author through [GitHub](https://github.com/tjyderrien).
