# Backlog

Everything after the stages of `PLAN.md`. One line per item; Russian only where it names a screen or a label.

How it stays true (the rule is in `CLAUDE.md`, "Code conventions"):
- A branch that completes or changes an item updates this file in the same branch: a finished item moves to Done with its branch name, PR and date left empty. New ideas found during the work go to Queue.
- Every branch that edits this file also fills the empty PR numbers and dates in Done: `git fetch`, then `git log --merges --oneline origin/main`, date from the merge commit.
- "In progress" lists only branches that exist.

## In progress

| Item | Branch |
| --- | --- |

## Queue

### Wave 0. Loose ends

- Gender-neutral award texts: the badge name "Снял кассу" (printed at a player's name on game sheets and the player card) and the «Меценат» rule "больше всех оставил на столе" assume a man; Player has no gender, so reword them impersonally (as "оставлено 12,30" already is). "Бабл-гёрл" is a deliberate joke name: decide whether it stays.
- Flaky browser test: `test_browser_theme.py::test_overlay_within_the_sync_interval[public]` (a display timing check) failed once in a full parallel run during `structure-editor-fix` and passed alone; make its timing independent of load. Same class, seen during `security-bumps`: `test_failed_level_sound_falls_back_to_the_gong_and_retries` (on Django 6.1.1 too) and `test_browser_timer.py::test_progress_bar_is_thick_and_follows_the_clock`. Seen during `collect-taps`: `test_browser_theme.py::test_pause_cancels_a_level_sound_still_loading` (once in a full run, once in 8 runs alone; it waits 5 s for a level with 3 s left). Seen during `cash-quick-start`: `test_browser_theme.py::test_winner_sound_stops_when_the_winner_goes` (once in a full run, 8 of 8 alone; 4 s for the sync and the overlay before it) and `test_pause_cancels_a_level_sound_still_loading` again (once in 8 runs alone). Seen during `cash-exit-money`: `test_browser_theme.py::test_winner_goes_away_after_an_undo` (once in a full run, 5 of 5 alone; 4 s for the sync and a 1 s overlay before the winner). Likely cause on a WSL2 machine: its wall clock was measured stepping back about 2.5 s every 30 s, which replays a level change; CI is not affected so far. Also, `-n auto` on 32 CPUs can exhaust Postgres's 100 connections ("too many clients already"): cap the workers or raise `max_connections` in the dev compose file.
- Python 3.15 in a branch of its own, not through Dependabot's image-only PR #70 (CI would keep testing on 3.13 while production runs 3.15): `Dockerfile`, `.python-version`, `pyproject.toml` (`requires-python`, ruff target and the fixes it brings), PyYAML at least 6.0.4 in the lock (6.0.3 has no 3.15 wheel), `ci.yml`, `sonar-project.properties` and the docs together; an `ignore` rule in `dependabot.yml` for new Python minors of the image.
- shellcheck for `deploy/*.sh` in pre-commit or CI (a one-off run is clean; today nothing runs it).
- Live screen behavior audit: messages after actions (readable long enough, no stacking, never over buttons), sheets on native `<dialog>` / Popover, keyboard access. No new dependencies. Dismissable toasts done (`toast-dismiss`).
- Lineup ("Состав"): removing a player and adding them again silently loses the paid mark (going back from "Сбор", "убрать", then "+" makes a new unpaid row, and the lineup never shows who has paid). Warn before removing a paid player, or keep the mark.
- The toast covers the lower rows on "Сбор" (with 10 players at 390x844, "отменить" and "×" lie over the 8th row's "Принять"). Checked: `toast-dismiss` does not cover it, it only made toasts closable; the place is the same (5rem from the bottom). Part of the live screen behavior audit above ("never over buttons").
- Racy browser test: `test_browser_collect.py::test_play_started_and_the_money_taken_elsewhere[cash]` fails now and then in a parallel run (1 of 10 runs of its file on `main` too, seen during `cash-exit-money`): it reads "entry paid" from the database right after the first answer, while the second tap may still be on its way. Wait for the second mark before the assertion.
- `test_concurrency.py::test_parallel_eliminations_get_distinct_orders` failed once. On recurrence capture the full trace and check the locking when places are assigned (`actions.eliminate`, `_next_out_order`).
- "Повторить" for the other live buttons (rebuy, add-on, top-up, bust) still resends only the last failed request; the paid taps have a queue since `collect-taps`. Consider putting them on the same queue.
- django-tailwind-cli out of the runtime image: it is needed only to build the CSS, but `{% tailwind_css %}` (four base templates) imports it, and through it semver. Replace the tag with a plain `<link>` to `css/tailwind.css`, move the package to a `build` dependency group (in the dev defaults), list the app in `INSTALLED_APPS` only when importable or in a build setting, and sync the runtime venv without the group (the `assets` stage syncs it).

### Wave 1. End of the 2026 season (deadline: the last game of December)

- Printable diplomas: a print stylesheet for titles and diplomas, to hand out on paper. No new dependencies. Mockup first.
- Excel export, together with a printable season ledger.
- Year report: the shared-rank line names the others in the nominative ("2–3 место · наравне: Марина") because `Player.label` cannot be declined; the mockup's "вместе с Мариной" needs a stored instrumental form per player (or another wording). Decide before the first January release.

### Wave 2. Redesign "Ведомость 2.0" (mockups first, one branch per item)

- Front page "Стенгазета" instead of the redirect from `/`: the latest evening and its winner, the season leader, fresh awards, a game in progress. Chosen direction: a hybrid (the newspaper masthead and headline, the "Гонка сезона" chart as the one hero, stamps and the chip as details).
- Palette and paper: try 2-3 token variants on the canvas before touching `tokens.css`.
- Chip preloader: waiting for chip photos; a mockup first.
- Stamp animation: "Баланс сверен" and the winner stamp land on the sheet once; off under `prefers-reduced-motion`.
- Row reorder animation when a table is sorted; animated digits on the blind timer.

### Wave 3. The evening, live

- Theme nights, next steps found while building them: an add-on announcement (ADDON_ON is not an event yet), the theme's accent on the overlay presets too (the break screen has it since `theme-break-art`), and a sound for the level change in place of the beep.
- Theme covers are checked by their first bytes only (no imaging library): no pixel size limit and no downscale. If covers get heavy or odd-shaped, resize on upload (that needs Pillow, a new dependency).
- Display push instead of the 1 s sync, if the polling cost ever matters: SSE (or WebSocket) needs ASGI (uvicorn workers or Daphne; async views or Channels), a cross-worker pub/sub (Postgres `LISTEN/NOTIFY`, no new service, or Redis) fed by `live.actions.perform`, one long-lived connection per display, Caddy passing the stream unbuffered (`flush_interval -1` for SSE) and polling kept as the fallback. A cheaper middle step: a 2-query "anything new?" check (latest action pk and undo time) with the full state every few seconds.
- Blind timer and display (табло) checked at a real table (the live screen itself was checked at a real game in October 2026); the first theme evening is that check.
- Табло 2.0: bust announcement with the place, a bubble banner when one player is left before the money, bank and players left, a winner screen. First slice (bust with the place, bubble burst, winner, themes) done in `theme-nights`; left: the bubble banner while one player is left before the money, bank and players left.
- "Итоги вечера": a phone screen right after a game ends (dark table, a falling chip, the winner large, places appearing one by one, a badge stamp). Poster style per `CLAUDE.md` "Celebration pages"; it doubles as the final screen of Табло 2.0.
- Live cash game closed the next day: the 2026 audit found cash games finished about 20 hours after the start, so "ЗАВЕРШИТЬ" was pressed the next afternoon. Any duration figure must not trust the finish time of a cash game; consider a reminder on the live index for a game left open overnight.
- "Хроника вечера" on the game sheet: a timeline of seats, top-ups, rebuys and exits from the live action log (live games only, public fields only). Mockup first.
- Cash live screen: chips given by the club (a free top-up that does not increase the buy-in), for the rare case when the club gives chips instead of money. These chips must not go into `Result.chips_out`: that is the stack a player leaves with, and since `cash-exit-money` it is computed from the money given out (or typed behind "Фишек больше"), so it feeds «Меценат» and "оставлено". Log them separately (an action of their own), with the buy-in untouched.
- Leftover check: warn when a finished cash game's leftover is unusually high (threshold in Season), since normal remainders are 0 to 50 lei.
- Manual game entry in the admin (admin-game-entry): two-step add view (season first), result columns by season kind, a balance block.

### Wave 4. Stories

- "Книга рекордов": biggest win, longest in-the-money streak, longest tournament, most crowded evening. Longest tournament only from live games (the 2026 audit found start and end times only there).
- "Маршрутный лист": where the club has played, how often, who hosted most. Blocked on data: the 2026 audit found `Game.location` empty on every game, live ones included, and no link from a game to a host player.
- "Кто кого выбил": an optional tap on a bust in the live screen; feeds a badge and a "nemesis" line. Must stay optional at the table.

## Deferred

- Switching the club to the app from the 2027 season (a season that is not sheet-managed).
- A shareable evening summary for the club chat (link preview).
- "Очная ставка": head-to-head comparison of two players.

## Done

Newest first. Dates are local (Europe/Chisinau), from the merge commits. Dependabot version bumps are not listed.

| Item | Branch | Merged | PR |
| --- | --- | --- | --- |
| Cash exit ("Выход") asks for the money only: one field "Выдано" with the chips at the season rate under it ("= 19 000 фишек"), and the stack is computed from it on save; "Фишек больше" opens the chips field, filled in, for a player who leaves some on the table; chips worth less than the money given out still only show a warning; the money is at most 1 000 000, a typed stack at most ten times that at the season rate; existing exits unchanged | `cash-exit-money` | | |
| "Начать кэш" on a finished live tournament's sheet (organizers only): a cash game on the same date and place with everyone who played, the busted ones too, opened at "Состав", nobody marked as paid; offered for 12 hours after the live finish; a repeated tap, or a cash game already in progress, leads to the existing game; the season as on the start form | `cash-quick-start` | 2026-12-13 | #86 |
| "Сбор": paid taps no longer get lost or undone. A tap updates only that player's row, the totals and the bottom bar, without the board animation that swallowed the next tap; taps are sent one at a time in order, and the board's poll waits for them; a paid row shows "Сдал" as a plain mark, and clearing it is a confirmed step behind the player's name; after a lost connection "Повторить" resends every kept tap in order with its own key, and until then other actions on that player are stopped with a hint; a tap the server refuses outright (4xx) is dropped with a toast and a fresh board | `collect-taps` | 2026-12-13 | #85 |
| Django 6.1.1 -> 6.1.4 (CVE-2026-132092 critical, CVE-2026-124827 high, and the other fixes of 6.1.2 to 6.1.4) and filelock 4.2.4 -> 4.5.1 (dev only, through pre-commit and virtualenv) in the lock: pip-audit and the Trivy image scan clean again, no ignore entries | `security-bumps` | 2026-12-12 | #82 |
| Progress icon on the display (табло): a small tractor (inline SVG, paper, facing right) rides the head of the level bar and of the break screen's bar, its front on the fill edge, clamped to the bar, bobbing gently while the clock runs (still when paused, finished or under reduced motion), visible in the last-minute red; a theme's own "Значок прогресса" (png or webp with transparency, checked by its bytes: format, alpha, 16 to 512 px, 1:2 to 4:1, up to 512 KB; stored in the database and served by its hash like the cover) replaces it, the whole theme winning; the preview shows it. Theme admin: empty sound choices read "Встроенный гонг" (level change) and "Без звука" (events) | `progress-icon` | 2026-12-05 | #78 |
| Табло: фидбэк живой игры (a club evening with music in the room): the display is always dark (felt tokens, the rest of the site stays paper); a thick level progress bar under the clock, also on the break screen; the last minute of a level turns the board stamp red until the level changes (not on breaks); a loud synthesized gong at the level change instead of the beep, or the theme's own level sound (new slot on the theme); a default theme (at most one) used when no theme is active, the active theme winning as a whole, with the theme admin showing which sound slots are empty and what plays instead; the effective theme shown on the live board and the structure page; the bust that leaves one player pauses the clock in the same action (an undo leaves it paused and says so); no ante on the display | `tablo-feedback` | 2026-12-05 | #77 |
| Structure editor on the phone, after a club evening: typing no longer loses the field, the caret or the scroll. A row saved on every "change" and its answer replaced the whole editor, the field being typed in included (a scripted refocus closed and reopened the keypad); now a row saves when focus leaves it (or the page is hidden) and its answer is that row only, held back while focus is in it or the row changed since it was sent; every save has its own idempotency key; a refused row kept as typed and a failed save (no answer, 10 s timeout, server error) are marked unsaved, red outline and note, until a save of that row succeeds; a poll is held back only when it would replace the field in use or a row being saved, so nothing else ever freezes the board; Enter ("Далее") goes to the next field, then the next row, never a native submit; a new row gets the focus, above the bottom bar | `structure-editor-fix` | 2026-12-05 | #76 |
| Structure editor: the big blind fills in as twice the small one while it is typed, until the big blind is typed by hand in that row (a saved big blind that is not twice the small one stays by hand after a re-render); an empty big blind is saved as twice the small one; blinds at most 1 000 000 | `structure-editor-fix` | 2026-12-05 | #76 |
| Structure editor: no ante column (the club plays without); a posted ante is ignored, an edit keeps a level's ante, a new level gets 0; the model and the admin forms unchanged | `structure-editor-fix` | 2026-12-05 | #76 |
| The toast template's comment rendered as text on the live screens | `fix-toast-comment` | 2026-11-21 | #69 |
| semver 3.1.0 -> 3.2.0 in the lock (CVE-2026-140095, HIGH, fixed in 3.1.3; it comes in through django-tailwind-cli and so sits in the runtime image): pip-audit and the Trivy image scan clean again, no ignore entries | `structure-editor-fix` | 2026-12-05 | #76 |
| Live screen behavior audit, first slice: dismissable toasts ("×", a sideways swipe, Escape from inside; dismissing removes the element, and so does the end of the fade; a drag that starts on a toast never clicks "отменить" or what lies under it) | `toast-dismiss` | 2026-11-21 | #68 |
| Bust while rebuys are open: in the rebuy stage every "ВЫБЫЛ" opens the bust sheet, which asks "Ребаи ещё открыты. <имя> выбывает без ребая?" and offers "Ребай +<цена>" beside the bust (one sheet with the near-money lines too; focus on "Отмена"), since a mis-tap is now announced on the display | `bust-while-rebuys` | 2026-11-21 | #67 |
| Theme admin cleanup and break art: sounds managed only on "Звуки" (the event rows keep the select, with a player that follows it; a sound's file can be replaced, its format and size shown; file inputs drawn as the admin's secondary button), a theme accent colour (3:1 on ink) and a cover image (jpg, png, webp by their first bytes, no SVG, 3 MB, stored in the database, served by its hash) for a split break screen; the add-on note on the break screen | `theme-break-art` | 2026-11-20 | #66 |
| Display (табло) fixes before a club evening: theme sounds end with their overlay (300 ms fade; the winner's plays once to the end), the break music loops while the break runs and stops on pause, row change or theme off; sync every 1 s with a debounced "нет связи" (cost measured in `docs/deploy.md`), gunicorn `max_requests` 20000 with jitter; starting the final stage on the add-on break moves the timer on (one action, the undo keeps the stage recoverable) | `tablo-evening-fixes` | 2026-11-20 | #65 |
| Debian security fixes in the runtime image without waiting for the base: `apt-get upgrade` in the runtime stage (an unreachable mirror fails the build), its cached layer expired daily on the server by `APT_REFRESH`, a test that a failed build stops the deploy; expired `.trivyignore` entries removed | `image-apt-upgrade` | 2026-11-20 | #64 |
| Theme nights (Тематика) on the display (табло): admin themes with captions, overlay presets and uploaded sounds (stored in the database); bust with the place, prize-place bust, bubble burst, winner, rebuy and the break screen with tips, from the action log; the club's own stamp when no theme is active; a preview page (the first slice of Табло 2.0) | `theme-nights` | 2026-11-20 | #63 |
| Season 2027 alongside the sheet: a new season (live screen, import, an organizer in the admin) copies the rules and "Ведётся в таблице" from the previous year's season of its kind; a season without a finished game is kept out of `/`, the header nav and the year switchers; `Season.sheet_title` maps a tab with any name to its season (superusers) | `season-2027` | 2026-11-19 | #61 |
| "Годовой отчёт за 2026" (форма № 7): club and player pages in the poster style, the release (organizers close the year in "Годовые отчёты", 1 January fallback, preliminary pages for organizers only), `club.YearClosure`, links from the card, `/honors/` and the standings | `year-report-pages` | 2026-11-16 | #60 |
| Data check for the year report on production data: which year-report figures 2026 data can produce; result recorded in `PLAN.md` Stage 10 (duration, «Меценат» and hosts dropped; bubble only where every place is known) | `year-report` | 2026-11-16 | #59 |
| Design decisions in the docs: "Celebration pages" in `CLAUDE.md` (poster style, `poster-red`, motion) and the year report, front page and "Итоги вечера" items | `design-decisions` | 2026-11-16 | #58 |
| Backup and uptime monitoring on Cronitor heartbeats: `MONITOR_BACKUP_URL` / `MONITOR_SITE_URL` (renamed from `HEALTHCHECKS_*`), failures as `state=fail` through `deploy/monitor-ping.sh`, the URL never printed; runbook for the monitors and the server switch | `monitoring` | 2026-11-15 | #57 |
| No currency word on the public site and the live screens ("Итог", "закупки на 15 020", "закупок на 7 400", "оставлено 12,30", "закупка 50 = 5 000 фишек", "Вход 50 не сдан."); the admin keeps units; a test renders every club and live template and fails on the word | `less-lei` | 2026-11-15 | #56 |
| `/honors/`: a badge gets a matrix column only once someone has earned it; every badge keeps its rule, an unearned one noted "ещё никем не получен" | `honors-fixes` | 2026-11-15 | #55 |
| `/honors/`: a short rule per title (`title_rules()`), figures from the settings | `honors-fixes` | 2026-11-15 | #55 |
| Live start form: "Турнир" / "Кэш" only, the season is the date's year of that kind (created with the previous rules if missing); a date outside today's year asks first; the blind timer field hidden for cash and ignored by the server | `live-start-form` | 2026-11-15 | #54 |
| Backlog Queue in waves, with the newly agreed items | `backlog-roadmap` | 2026-11-15 | #53 |
| Cash leftover is a dropped remainder, not a pot: wording, Stage 8 cancelled | `cash-remainder` | 2026-10-27 | #42 |
| Stop tracking local Claude Code settings; deny git writes in `.claude/settings.json` | `claude-settings` | 2026-10-27 | #41 |
| One tracked backlog (this file) | `backlog` | 2026-10-27 | #40 |
| Group codeql-action updates in Dependabot | `dependabot-codeql-group` | 2026-10-27 | #37 |
| Faster browser CI job (no apt installs for Chromium) | `ci-browser-speed` | 2026-10-27 | #36 |
| Skip the test jobs on pull requests that cannot affect them (`changes` job) | `ci-path-filter` | 2026-10-27 | #35 |
| Sheet sync report layout | `sync-report-layout` | 2026-10-24 | #34 |
| Sheet import of chosen dates | `import-date` | 2026-10-24 | #33 |
| Parallel test suite (pytest-xdist) | `test-speed` | 2026-10-19 | #32 |
| Phone nav fixes | `phone-nav-fixes` | 2026-10-19 | #31 |
| Lineup player search (layout and diacritics independent) | `lineup-search` | 2026-10-19 | #30 |
| Player card and history by year | `player-years` | 2026-10-19 | #29 |
| Organizer login link "Проходная" in the header | `header-login` | 2026-10-19 | #28 |
| Live lineup and entry collection ("Состав", "Сбор") | `live-lineup` | 2026-10-18 | #27 |
| Sheet sync from the admin | `sheet-sync` | 2026-10-09 | #20 |
| Badge matrix headers on two lines | `honors-matrix-headers` | 2026-10-01 | #18 |
| Honors board polish | `honors-polish` | 2026-09-30 | #17 |
| Track `CLAUDE.md` and `PLAN.md` in the repository | `track-project-docs` | 2026-09-30 | #15 |
| Fresh base images in CI, weekly image scan, no pip in the runtime image (landed with #15) | `image-refresh` | 2026-09-30 | #14 |
| CI split into jobs, `ubuntu-24.04`, SHA-pinned actions, Dependabot for GitHub Actions, CodeQL (landed with #15) | `ci-split` | 2026-09-30 | #13 |
| Achievements pages ("Доска почёта", player card, game sheets) | `achievements-pages` | 2026-09-30 | #12 |
| Achievements rules and calculation | `achievements-core` | 2026-09-30 | #11 |
| Public-site organizer login ("Проходная") | `login-page` | 2026-09-29 | #10 |
| Page transitions and the blinds bar | `transitions-and-blinds-bar` | 2026-09-28 | #9 |
| Favicon and players list sorting | `favicon-and-players-sort` | 2026-09-28 | #8 |
| Blind timer and display (табло) | `blind-timer` | 2026-09-28 | #6, #7 |
| Automatic deploys from GitHub, with the CI key's forced command | `ci-deploy` | 2026-09-28 | #5 |
| Deploy scripts for CI | `ci-deploy-scripts` | 2026-09-28 | #4 |
