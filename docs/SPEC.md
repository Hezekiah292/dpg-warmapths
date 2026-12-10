# Warm Path Engine v3 — the user's spec (8 Dec 2026), verbatim steps

> For DPG (buyers, unattended), see `docs/DPG.md`: it says where the engine now differs from this spec.

Each agent step becomes a fixed code rule. When a rule isn't sure, the row is dropped or flagged for the user; code never guesses.

1. Clean the input: code refuses names with titles, extra links or empty fields.
2. Profile: anyapi `/linkedin.profile`, then harvestapi by name with company filter.
3. People from the profile:
   * Recommendations: code reads the giver's or receiver's name, link and quote straight from the reply.
   * Entries: Google (mrscraper), AI Overview, AI Mode, DuckDuckGo. Code takes names only from structured fields: author lists, inventor lists, "co-founded with", team lists.
4. Name rules (replace the agent review):
   * Keep only names of 2 to 4 words, each starting with a capital letter.
   * Drop words like Inc, Ltd, University, Journal, Fund, Capital or Team, any place name, and the investor's own name.
   * Initials: "RS McIntyre" becomes Roger S. McIntyre only if the same reply has exactly one full name with that surname and matching initials. Otherwise it's dropped.
   * Your approval gate stays: code lists the names, you approve or delete.
5. Links from the raw files: a link counts only if both are true:
   * the link's slug contains the first and last name;
   * the person's full name is within about 300 characters of the link in the same reply.
   * Exactly one such link means it's accepted. Zero or two or more means the person goes to step 6.
6. Paid link-finding: harvestapi by name → Apollo (domain known) → Sales Navigator last. A result counts only if the name matches exactly and the profile's employer or school appears in the person's source evidence. On a rate limit, go to the next tool. Stop at 30 linked.
7. Other sources: for investors with 9 or fewer warm paths, the same tools and the same name rules (step 4).
8. Links for them: step 5, then step 6.
9. Final check (replaces A–Z and deep check): code drops a row if any of these fails:
   * the name passes the step 4 rules;
   * it's not the investor;
   * one saved reply contains both the person's and the investor's names;
   * the link passed step 5 or step 6;
   * it's not a duplicate.
10. Outreach columns from templates, by source type:
   * Recommendation: the first sentence of the quote.
   * Paper: "Co-authored '<title>' (<journal>, <year>)".
   * Patent: "Co-inventor on '<title>' (<number>)".
   * Company: "<role> at <company> with <investor>".
   * Opener: "I saw that you " + the hook.
   * Strength: recommendation or co-founder means strong, paper or patent with 6 or fewer authors means medium, anything else is weak.
11. Final file.

## How the engine is run (user's standing rules from this project)
- Only the engine code calls Monid (api.monid.ai). Nothing else does.
- Every call is saved (tool + exact input = key) with its reply; a saved reply is reused free and never sent twice, across runs.
- All calls go out at once; no limit on calls in flight. Nothing waits: each item moves to its next step as soon as its own input is ready, never before the data it needs.
- Budget: one total budget signed once per run at start; it is the cap. Going over is fine if the overspend is $5 or less. No other spend stop. A tool whose real charges are $0 reserves $0.
- Bell: a stop time set at start; no new calls after it.
- A call type stops at whichever comes first: more than 20% repeats (checked only after 20 calls), or 20 calls with 0 names. The user answering "Approve" resets that tool's count to 0 and it continues.
- The user is asked only at intake, for spend, for name approval (step 4), and at the final gate.
- Never invent or assume an answer the user did not give: ask one short question.
- Code is frozen during a run.
- One command runs steps 1–11 end to end.
- 30 linked per investor stops link-finding for that investor. Investors with more than 9 warm paths skip step 7.
- Output: one spreadsheet with the warm paths and their columns.

## Changes from the user (8 Dec, after the first build) — all must be done
A. Step 3 recommendations: the link that comes in the reply is kept as is, with no re-check. Half names (e.g. "Hing W.") from a recommendation with its link are kept, not flagged.
B. Steps 4 and 8, name review: done by 20 agents in parallel, not code rules. The engine writes the names with their reply text into batch files under <out>/agent_tasks/<step>/, pauses, and continues when every batch has its verdict file. Agents delete junk, expand initials and confirm the tie, with a quote. Then the user approves.
C. Step 7: what to search for each investor is written by an agent (the same agent-task mechanism), then run with the step 7 tools. Search queries are never put in quotes.
D. Reuse the saved replies from the 8 Dec runs (read-only): /home/user/wpe2-runs/root/clients/meridius/calls/ledger.jsonl plus replies/. A call with the same tool and input is never paid twice.
E. No "may have been charged": for a call with no saved reply, the engine asks Monid for that run's record. If it was charged, use its reply; if not, send it again.
F. A mid-run code change is applied only after the user types "Approve", once shown exactly which data would be lost. Otherwise it applies next run.
G. Ask the user about wealth and fame exclusions (e.g. Sergey Brin, Paul Allen) at the name approval.
H. Price never decides the order of calls.
I. After step 6 finds a link, everyinfra /linkedin/person_profile (input {"body":{"username":"<link>"}}) gets the profile. Code compares the employer, school and field with the person's source evidence. A mismatch removes the link (a namesake).
J. Output: a "Dropped" sheet listing every removed row and the reason.
K. Step 9 final check: two separate agent checks (agent-task mechanism; check 1 and check 2 by different agents over all rows). A row is removed only per their verdicts.
L. Fix the opener template so it reads naturally, e.g. "I saw you wrote on <investor>'s LinkedIn that ..." for a recommendation, not "I saw that you Paul is ...".
Not added: Part B, approved/added-names files, endorsements.

## Round 3 changes from the user (8 Dec)
M. Step 7 also runs YouTube search, industry search and page reads (as on 8 Dec), plus Google, AI Overview, AI Mode and DuckDuckGo.
N. Step 9: a row both checks fail is dropped. A row only one check fails goes to a Fable deep-check agent task (one more agent-task batch). The rule, exactly as on 8 Dec: from the raw files, decide DROP_ROW (no real tie to the investor), REMOVE_LINK (the tie is real but the link is wrong or unproven) or KEEP, with a quote.
O. Step 5: read LinkedIn links from ALL saved replies of this run, not only the replies asked for that person.
P. Every call must return: the engine never re-sends a call on its own. If a call has no run id or no reply, the engine keeps waiting or asking Monid. Only the user's explicit override on the terminal allows a re-send.
Q. An approved mid-run code change restarts the whole run (budget signed again, spend from $0, saved replies reused). The user agreed.
R. Steps 3 and 7: the full reply text goes to the 20 name-review agents (step 4 / step 8 agent tasks), and the agents pull the people's names themselves, each with a quote from the reply, in addition to the names code reads from structured lists.

## Round 4 changes from the user (8 Dec)
S. Co-authors are always "strong". The agents go deep on the actual authoring: paper title, journal, year and the person's part in it (e.g. co-first author, corresponding author), from the reply text, with a quote.
T. Co-authors and co-inventors found by step 7: the agents give the paper or patent title (and journal/year or patent number) from the page, so these rows are kept, not dropped.
