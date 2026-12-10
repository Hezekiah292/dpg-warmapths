# DPG: buyer warm paths, run unattended

This copy of the engine maps warm paths to **decision makers at buyer companies**, not to
investors. It runs from start to final file with no question asked. The only limit is the
budget cap you give it at the start (about $50 for DPG).

`docs/SPEC.md` is the original spec (8 Dec, for investors), kept as written. Where this file
and SPEC.md differ, this file is how the DPG engine works.

## The buyer list (step 1)

A `.xlsx`, `.csv` or `.json` file with one row per decision maker. Column names are matched
loosely (case, spaces and punctuation don't matter):

| Needed | Accepted column names |
|---|---|
| Name | `name`, `full name`, `decision maker`, `contact`, `prospect`… or `first name` + `last name` |
| Company | `company`, `company name`, `account`, `organization`, `employer`, `buyer`… |
| LinkedIn link | `linkedin`, `linkedin url`, `linkedin profile`, `profile url`… |
| Role (optional) | `role`, `title`, `job title`, `position`… |

**Every other column is kept** and comes out again next to that decision maker's rows in the
final file (a column whose name clashes with an engine column is shown as `input: <name>`).

Rows are tidied before they are checked: `Dr. Jane Doe, PhD (she/her)` becomes `Jane Doe`,
`Doe, Jane` becomes `Jane Doe`, `linkedin.com/in/x?trk=1` becomes `https://linkedin.com/in/x`.
A row is refused, and printed as `Refused: <name> (<reason>)`, only when the name, company or
LinkedIn profile link is missing or wrong, or when the same LinkedIn link came earlier.

## Starting a run

```bash
cd /home/user/dpg-warmapths && MONID_API_KEY=<key> nohup python3 -m wpe3 supervise --buyers /path/dpg_buyers.xlsx --budget 50 --bell 2026-12-11T09:00:00+00:00 --out /path/dpg-run --calls /path/dpg-calls --pitch "one line on what DPG offers" >> /path/dpg-run/supervise.log 2>&1 < /dev/null &
```

Or the same with the start file, which also makes the paths absolute and starts only once per
`--out` folder:

```bash
MONID_API_KEY=<key> /home/user/dpg-warmapths/start_supervise.sh /path/dpg_buyers.xlsx 50 2026-12-11T09:00:00+00:00 /path/dpg-run /path/dpg-calls --pitch "one line on what DPG offers"
```

- `--budget 50`: one cap for the whole `--out` folder, across restarts. When it is reached,
  no more paid calls go out and the run finishes with what it has.
- `--bell`: the time the final file must be written by, with its time zone.
- `--pitch`: used by the final agents to write openers about DPG's product.
- `--agents 20` (default), `--agent-model opus` (default): the Claude Code agents the engine
  starts itself (`claude -p`, one per task file, restarted up to 3 times if one stalls or fails).
- `--sites a.com,b.com`: step 7 site searches. The default is press-release, podcast and
  speaker sites; give DPG's industry sites here.
- `--agents-outside`: only if you want to run the agents yourself (the engine then waits for them).

## What happens without you

- No questions: no budget sign-off, no name approval, no "write the final file?".
- The engine starts and restarts its own agents; `python3 -m wpe3 check <task>` lets an agent
  check its own verdict files before it stops.
- Tools restart themselves: a rate-limited call waits and is sent again (search calls until
  the bell, or they move to a backup tool: DuckDuckGo → Google → AI Overview, AI Mode → AI
  Overview, page reads → DataForSEO); server errors are sent again up to 5 times; a free failed
  run is sent again once; and no tool stays switched off for the rest of the run.
- A call that hangs is given up after 10 minutes for its record, so one stuck call can't hold
  the rest.
- A progress line every 5 minutes in `supervise.log`.
- Loud failures: 25 key or balance refusals in a row (dead key, empty Monid balance) stop the
  run with exit code 4 and a clear message, instead of finishing with 0 rows.
- The supervisor restarts the run if it crashes and stops on: finished (0), nothing to run (3,
  e.g. the `claude` command is missing) or Monid refusing the key (4).

## Buyer warm paths

- Search agents (step 7) get the decision maker's company, role and **work history** (up to 12
  jobs from their LinkedIn profile) and look for past colleagues, shared boards, events,
  press releases and podcasts.
- Investor-only rules are gone (portfolio founders, investor opener, the old Meridius saved
  searches, wealth/fame wording). A salesperson or vendor whose only tie is selling to the
  company is not a warm path.
- The final A–Z check rates ties for a buyer intro (a current or former direct colleague with
  overlapping time is strong) and writes the opener with the pitch.

## The final file (`warm_paths.xlsx`)

- **Warm paths** (verified LinkedIn link), **Extras** (no link), **Dropped** (every removed row
  and why). Columns start with `company`, `decision_maker`, `role`, then the engine's columns,
  then your own input columns. Rows are grouped by company in the buyer list's order.
- **By company**: one row per buyer company: decision makers, warm paths, strong / medium /
  weak, extras, and the decision makers with no warm path yet.

## Not done yet

- No new backup tools for harvestapi, Apollo, YouTube or everyinfra; they come back after a
  pause but have no second tool.
- DPG's industry sites for `--sites` are not known yet.
- Nothing installs the `@reboot` line: cron isn't on this machine.
