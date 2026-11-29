# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

"Tout Compte Fait" (formerly "compta") — a Flask household budgeting web app. French UI/domain vocabulary throughout (see design docs in `docs/superpowers/specs/`). Core use case: a couple with a shared (common) pot plus one private personal pot each; multiple households use the same instance, fully isolated from each other.

## Commands

```bash
# Activate venv (already created at ./venv)
source venv/bin/activate

# Run dev server
FLASK_APP=app flask run
# or
python run.py

# Run all tests (parallel, ~20 s; needs pip install -r requirements-dev.txt)
pytest -q -n auto

# Run a single test file / test
pytest tests/test_operation_routes.py
pytest tests/test_operation_routes.py::test_add_operation

# DB migrations (Flask-Migrate/Alembic)
flask db migrate -m "message"
flask db upgrade

# Docker (production-shaped, MariaDB backend)
docker compose up -d --build
```

No lint/format tooling is configured in this repo.

Config selection is via `APP_CONFIG` env var (`development` | `testing` | `production`, see `config.py`); `python run.py` reads `APP_ENV` instead (default `development`). Tests always force `testing` config (SQLite in-memory, CSRF disabled) via `tests/conftest.py`.

## Architecture

Layering is intentional — **routes are kept thin**; business logic lives in `app/services/` so it stays reusable by a future JSON `/api/` for a mobile app (per design doc). When adding a feature, put calculation/decision logic in a service function, not in the route handler.

```
app/
├── models/      SQLAlchemy entities (app/models/__init__.py re-exports all)
├── services/    pure business logic — budget math, alert detection, email sending
├── routes/      Flask blueprints, registered in app/__init__.py:create_app()
├── templates/   Jinja2 + HTMX fragments (files prefixed `_` are HTMX partials)
└── static/      CSS/JS
```

### Data model & budget math (`app/services/budget_service.py`)

- `Household` owns `User`s and `Pot`s. A `Pot` is `kind='common'` (whole household) or `kind='personal'` (visible only to its `owner_id` user); each household gets one common pot and each user one personal pot (`household_service`). `Category`, `Income`, `BudgetMonth`, `Operation`, `AlertLog` and `BankAccount` all carry a NOT NULL `pot_id`; none has a `household_id` (reach it via `pot.household_id`). Only `User` and `Pot` keep `household_id`.
- `BankAccount` belongs to a pot; CSV imports target an account, and `Operation` is unique on (`bank_account_id`, `bank_reference`).
- `Category.type` is one of `fixed_auto` | `fixed_amount` | `dynamic`:
  - `fixed_auto`: « Charge fixe (prélèvement) » — lump sum debited once a month (rent, subscriptions), no carry by default. Nothing is auto-generated any more: the real debit comes from bank sync (`auto_day` column is unused).
  - `fixed_amount`: lump sum, manually recorded.
  - `dynamic`: budget = `percentage` of the pot's disponible income, clamped by `min_amount`/`max_amount`.
- `BudgetMonth` + `BudgetMonthCategory` store the computed allocation per pot/year/month/category (`BudgetMonth` unique on `pot_id`,`year`,`month`). `base_allocated = budget_brut + carry_in`, computed by `recalculate_budget_month()`. **`carry_in` is fixed at `BudgetMonthCategory` creation time and never recomputed on subsequent recalculations** — this is intentional, to avoid double-counting carry-over across repeated recalculations within the same month.
- `BudgetAdjustment` is a manual reallocation between two categories within a month; effective budget for a category = `base_allocated + adjustments_in - adjustments_out` (see `get_category_effective_budget`).
- `income_start_day` on `Pot` (1-28, default 1) controls which calendar month an income "belongs" to for budgeting purposes (`target_budget_month()`) — relevant when salary lands late in the month and should fund the *next* month's budget. Spent is counted over the same budget month window (`budget_month_bounds`: from day `income_start_day` of the previous month). Saving a pot's start day (`income_service.reassign_incomes`) re-attributes its incomes, recomputes carry-ins oldest month first (the one place `carry_in` is rewritten) and deletes remise à flot plans from the first changed month on.

- Category families: `Category.family_id` groups the per-pot exemplars of one category (after_insert hook sets it to the row id when None). `Category.scope` = `shared` (one exemplar in every member's personal pot, later joiners included via `attach_shared_families`) | `own` (only its owner's personal pot) | None (common pot). Name and type are shared within a family; settings (amount, %, min/max, carry, constrained, provision) are per exemplar.
- All family logic lives in `category_service`: `create_category`, `update_family`, `rename_family`, `change_scope`, `change_type`, `delete_family`, `families_for`. `display_name` = Jinja global `category_label`, adding " (Commun)" / " (Perso)".
- Name uniqueness (case-insensitive) is checked per pot, only in pots the actor can access (`check_name_free`). A same-name category in another member's pot is absorbed into the shared family, never an error (that would reveal it).
- Safe deletion (`delete_exemplars`): bank movements go back to « À classer » in their bank account's pot (classification and category cleared); pending manual entries are deleted; `BudgetAdjustment`s removed; `AlertLog.category_id` nulled. `Category.operations` no longer cascades. Other members whose exemplar was deleted get a one-shot `CategoryNotice` banner. The `common_transfer` family is locked (no rename, type, scope or delete).
- Categories page is reached from the ⚙️ settings menu (`settings_menu` macro, desktop + mobile; no navbar entry, no Paramètres card). One-off dev script: `scripts/dev_categories_scope.py`.

### Operations, pointage & reconciliation

- `Operation` states: **bank movement** (`bank_reference` set; `is_bank_movement`), **pending entry** (`bank_reference` NULL, `classification='category'`; `is_pending`: manual expense awaiting its debit), **to classify** (`bank_reference` set, `classification` NULL; `is_to_classify`). `direction` is `debit`|`credit`; `classification` is `category`|`income`|`refund`|`internal`|`off_budget` (`refund` = credit tied to a category, counted negative in spent; `income` creates the linked `Income` via `Income.operation`). `bank_label`/`bank_date` are the bank's values; `entered_amount` is the amount typed manually before a link (set => the op is a reconciliation, `unlink` can split it).
- `pointage_service`: `classify(op, user, classification, category=None)` (raises `ClassificationError`; a personal-account debit may go to a common category, which moves `op.pot_id` to the common pot), `suggest(op)` (last classification of the same normalized label+direction in the pot).
- `reconcile_service`: window = bank date -10/+3 days and same amount (`candidates_for`); one candidate => auto-link at import, several => conflict row on the pointage screen, manual link allows any amount (`eligible_entries(movement, any_amount=True)`). `link`/`unlink` are single transactions.
- Pointage screen `/operations/pointage?tab=a-classer|en-attente|rapproches` (HTMX, whole panel swapped incl. badges); actions `POST /operations/<id>/classify|link|unlink`. `account_label(op)` (Jinja global) hides a personal account's name/bank from users who cannot access its pot — always use it, never print `op.bank_account` directly. Bank movements cannot be deleted.
- Spent per category is computed by one function (`budget_service.get_spent_for_category`) from classified operations only.

### Alerts (`app/services/alert_service.py`)

Daily APScheduler job (08:00) compares spend pace vs. ideal pace (day from `budget_day`) for `dynamic` categories only (fixed categories are lump sums and would always look "overspent" early in the month). Sends at most one email per category per alert type per 7 days (`AlertLog`), via `email_service.send_alert_email`.

### Real balance, free money & remise à flot (J4)

- `balance_service`: `pot_balance(pot)` = Σ `balance_value` (booked = Σ `balance_booked`) of non-archived accounts, unknown if one has no balance; `category_remaining` = 0 if the `BudgetMonthCategory` is closed (`closed_at`) else `max(0, effective − spent)`; `free_money(pot, bm)` = balance − manual pending entries − Σ remaining + J6 transfers still expected (common; a personal pot reserves its due transfer through the remaining of its « Virement vers le commun » category, `role='common_transfer'`). `close_envelope`/`reopen_envelope` only for the pot's current budget month; a closed envelope is not carried over (`_compute_carry_in`).
- `refloat_service`: one `RefloatPlan` per pot/budget month. Personal pot: created by `ensure_plan` once income is received, every balance is fresher than the month start and (household of 2+ members with a common pot) that month's common `ContributionPlan` exists, so the planned transfer is reserved (`_waits_for_common_plan`); `deficit = max(0, −free money)` measured with no plan, **frozen** (never recomputed; re-measured next month, so unabsorbed parts come back by themselves). Common pot: created only with its `ContributionPlan` (`contribution_service.new_refloat_plan`, deficit = −position), never by `ensure_plan`. Monthly share = deficit / `months` (1–6). Envelope part (`envelope_part`): personal = share; common = share × (1 − `split`) (slider « % virements / % enveloppes »). Auto cuts (`envelope_cuts`): prorata of pct, within capacity `min(remaining, brut − min_amount)`. They are only the preset of the sliders (`RefloatCut` is gone; manual cuts of the old table were not migrated).
- `recalculate_budget_month` applies them: `pot_disponible` = income − fixed (personal) or `contribution_service.common_disponible` (common, 0 while the month has no plan), dynamic `base_allocated = ceiling_service.report(bm).envelopes[cat].amount + carry_in`. Repeated recalculation is idempotent.
- `ceiling_service` (plafonds figés): `EnvelopePlan` (pot/year/month, `validated_at` = frozen) + `EnvelopeCeiling` (stored slider amount in € per dynamic category). `report(bm)` (never writes) returns an `Envelope(amount, auto, low, high, locked)` per dynamic category: amount = stored slider if touched (`auto=False`) else preset `dynamic_brut − refloat auto cut` **rounded DOWN to the euro** (both pots; also after the common solidarity extra cut when the floor stays ≥ `low`); `low = max(min_amount, spent − carry_in − net adjustments, 0)` (effective budget = ceiling + carry_in + adjustments; if `low` > `high` the ceiling is never stored above `high`); `high`: personal = amount + `unallocated` (capped by `max_amount` if set), common = 2 × max(brut, `max_amount`); `locked` (frozen or envelope closed; closing an auto envelope first stores its current amount as a ceiling, `pin_current`, called by `balance_service._set_closed`) → `high = amount`. Personal report also gives `unallocated` = disponible − monthly share − Σ amounts. Common J6 extra pass: the solidarity shortfall (`contribution_service.shortfall_with_dynamic`) lowers the auto unlocked envelopes (prorata pct, within amount − low) before validation; the rest goes to `unabsorbed`/`extra_unabsorbed`. API: `set_ceiling` (clamped to low/high then rounded to the nearest euro, kept inside the bounds; `CeilingError` frozen/locked), `reset` (deletes the stored sliders except the rows pinned on closed envelopes), `freeze`/`unfreeze` (`commit=False` to join the caller's transaction), `personal_waiting`, `validate_personal`, `reopen_personal`; `dynamic_total(bm)`.
- Every month is a J6 month (pre-J6 J4 member supplements were removed on 2026-11-15, data reset). A transfer received on the common account is classified `contribution` (formerly `refloat_transfer`) with `Operation.contributor_id` at pointage: no `Income`, never in `total_income`.
- « Plan du mois » (`plan` blueprint): `/plan` always shows ① Commun then ② Mon perso (the viewer's own personal pot only; ignores the session pot); element ids are suffixed with the pot id. Sliders post `months`/`split` to `/plan/<pot>/settings` (refused 400 when the month is frozen) and a ceiling `amount` (€) to `/plan/<pot>/ceiling/<cat>`; Slider and ceiling: whole euros (step 1, `min` = ceil(low), `max` = floor(high), both = the amount if they cross); each slider sits on its own full-width row (`.ceiling-row`) with a linked `<input type=number>` (same bounds, « € »); `app/static/js/plan.js` makes each follow the other while dragging/typing (no request) and the POST (`amount`, trigger `change` only: release or Enter/blur) returns, besides the figures, a hidden OOB `<span data-retained-for data-value>` with the stored (clamped) amount which re-syncs field and slider (`htmx:oobAfterSwap`); `--fill` CSS variable paints the filled track. Ceilings show without cents (Jinja filter `euros`; spent/remaining keep cents). The common section ends with a sticky bar `#transfers-bar-<pot>` « Virements proposés — A : N € · B : M € (provisoire|validé) » (no personal figure), refreshed OOB by every common response that changes shares (ceiling, settings/close/reopen via `_figures`, allocation, force/validate/reopen); responses are figures only (`hx-swap-oob`; the « ↓ ton virement » line `#my-transfer-arrow` is refreshed by the viewer's personal OOB), the slider is never re-rendered by its own POST, and common responses carry the viewer's personal OOB. Personal month validation: `/plan/<pot>/ceilings/validate|reopen` (personal pot only, else 404), against the common pot's month window. Clore/Rouvrir `/plan/<pot>/envelope/<cat>/close|reopen`. The common plan never shows personal figures, only « plafond atteint pour X ».
- Alerts `free_negative` (free < 0), `free_overdraft` (free < −Σ `overdraft_limit`: « risque de dépasser le découvert ») and `real_overdraft` (real balance < −Σ limit: « Découvert dépassé »): `PotAlertState` makes them fire (e-mail) once per crossing; checked at the end of `sync_connection` and in `run_daily_alerts`. `real_near` (less than `REAL_NEAR_MARGIN` = 100 € left before the limit) is never mailed.
- Navbar alert menu (no banners any more): `alert_service.nav_alerts(pot, today)` (read-only: no plan prepared, no month row created) lists the current pot's alerts most severe first — real overdraft (danger, pulsing badge), real near / free overdraft (else free negative) / pace overspending per dynamic category (warning), pace ahead (success, listed but not counted). `nav_badge` → (level, count, pulse); injected lazily once per page by the `nav_alerts()` context processor (failures logged, never break the page); button `#nav-alerts` in the desktop navbar, `#nav-alerts-mobile` next to the mobile pot switcher; hidden when nothing is counted.
- Pace day: `budget_service.budget_day(pot, y, m, today)` = (day reached in the budget month from `budget_month_start`, its real length) — used by the dashboard gauges, the daily pace e-mails and the menu (never `today.day` / calendar month length).

### Contribution au commun à reste à vivre égal (J6, `contribution_service`)

- One `ContributionPlan` per common pot/budget month (`prepare_if_ready`, `target_month`; waits for every member's salary unless `force`, then missing salary = 0). Month matching: common month (y, m) ↔ personal `BudgetMonth` with the same (y, m).
- `member_base(user, y, m)` = personal `total_income` − Σ personal categories `constrained=True` of type `fixed_auto`/`fixed_amount`. Common disponible = Σ bases − Σ common fixed brut; dynamic brut via `dynamic_brut`.
- `need(plan).total` = fixed + Σ ceilings (`ceiling_service.dynamic_total`) + provision `ProvisionAllocation`s + R (full `monthly_share` of the refloat plan) − surplus S (`max(0, position)`) − common `total_income`. Carry-ins excluded. The simulation (`need_for(..., dynamic=None)`) keeps Σ dynamic brut + R × split. Behaviour note: the floored part of the preset cut (beyond what the envelopes can absorb) is paid by the members through R. `shares(plan)` = frozen `ContributionShare`s if validated, else `split(plan)[0]` (`split_with_caps`: water-filling at equal reste à vivre R under the member caps, shares floored at 0, last member takes the rounding remainder; `split_raw` = that split in cents). Transfers are in whole euros: `round_shares` (one shared place, used by `split` and `simulation_service`) rounds each share UP to the euro, never above a member's cap (`min(ceil, cap)`), 0 stays 0; the extra euros stay on the common pot, frozen `ContributionShare`/snapshot hold the rounded values. `shortfall`/`adjusted` come from the unrounded `split_raw`; `shortfall` = part uncovered because of caps + Σ `max(0, share − base)` over contributors (`shortfall_from_split`, shared with the simulation).
- Validation: `validate` stores a per-member snapshot (`snapshot` = shares in cents); it counts only while current shares equal it. All members matching -> `ceiling_service.freeze` of the common ceilings in the same commit (before `status='validated'`), then `status='validated'`, shares frozen in `ContributionShare` (later salary changes ignored), mail via `alert_service.send_plan_validated_alerts` to `alert_recipients(common)` (negative variant has no figures). `reopen` allowed while today < start of month M+1; it unfreezes the common ceilings and every member's personal month of M in one commit. Personal validation (`ceiling_service.validate_personal`) waits for the common validation (`personal_waiting`), except for a 1-member household or no common pot (a 2-member household waits even before the first common plan).
- Triggers: `prepare_if_ready` runs from the daily `run_daily_alerts` job, when a salary is classified at pointage (`_prepare_household_plan`) and via `refloat_service.build_view`; `recalculate_household` after any change. `member_status`/`due_for`/`contribution_for` feed the plan page and personal pots (contribution amount, received, due only). A member's received beyond their own transfer lowers the others' dues prorata (`offset_dues`, floor 0); only what exceeds every due stays as surplus for M+1.
- Position = `free_money(common, M−1)` minus its `transfer_expected` (what a member did not transfer for M−1 is no receivable carried over as a debt: the shortfall is the household's; only the simulation, `count_expected=True`, keeps it while M−1 runs) − net bank movements of the common accounts dated from the start of M (already in the balance); when M−1 has no plan and nothing classified on the common pot (`_month_used`, e.g. created on the fly for the household's first plan), its envelopes' remaining is added back (never a deficit); otherwise, once M has started (`today >= budget_month_start(M)`; not for a simulation while M−1 still runs), `_unspent_freed` adds back per non-`fixed_auto` envelope its M−1 remaining minus what M carried in (M's frozen `carry_in`, or the carry flag when M has no row yet): unspent money nothing claims is free; a direct debit not passed yet still comes. Trade-off: a `fixed_amount` charge of M−1 debited late is freed, overstating the position once (self-corrects next month). `created_at` = preparation day; `contribution_received` counts transfers from its plan's creation to the next plan's (0 while the month has no plan); when M−1 has no plan it starts at the budget month start instead (those transfers are already kept out of the position). The validate form posts the `snapshot` it displayed: a different current snapshot -> `ContributionError('stale')` -> 409 with the refreshed fragment. On the common pot the dashboard « Revenus » = `common_income(...).received` (total_income + contributions received, extra ones included and never shared out, + net common spent paid through personal bank accounts; chart too), with « + N € attendus » = Σ due + `advance_pending`; daily pace alerts run despite `total_income == 0`.
- Solidarité (spec `2026-11-11-simulation-solidarite-design.md`): `member_cap(user, year, month, today, salary_in_balance=None, salary=None)` = `max(0, projection + Σ overdraft_limit des comptes perso non archivés − Household.solidarity_margin)` (marge réglée dans Paramètres → Foyer, `POST /settings/household`, défaut 0); projection = solde perso + salaire du mois M s'il n'est pas encore pointé − charges contraintes restant à passer jusqu'à la fin de M + contribution déjà virée pour M (si son plan existe) − contribution encore due pour le mois commun courant (seulement si ce mois ≠ M) ; solde inconnu ou périmé (`known` faux ou `as_of` avant hier) -> pas de plafond. `measure_caps` (dans la même transaction que la création du plan) fige les plafonds en `ContributionCap` à la préparation du plan ; `split_with_caps` (aussi `split`/`adjusted`) répartit à reste à vivre égal sous plafonds, le reste non couvert va dans `shortfall` ; `ContributionPlan.solidarity_adjusted` -> mention « Montants ajustés par solidarité » (sans nom ni montant). Plan validé : parts figées (`ContributionShare`), plafonds ignorés.
- Simulation (`simulation_service`, bloc `#simulation` de « Plan du mois » commun, `POST /plan/<common>/simulation`) : `simulate(common, user, today)` chaîne le même calcul pour le prochain plan à préparer (`peek_target_month`, lecture seule) avec les salaires saisis par le membre (`SalaryForecast`, visibles de lui seul ; champ vide = suppression, valeur non numérique/NaN/infinie/négative = 400, membre hors foyer = 404). Rien n'est écrit hormis ses `SalaryForecast` ; renvoie `None` seulement si le plan du mois de `peek_target_month` existe déjà (une fois le plan du mois courant créé, il simule le mois suivant). Résultat : « X devrait virer N € », jamais de chiffre perso de l'autre.
- Charge commune payée depuis un compte perso (spec `2026-11-15-avance-commun-compte-perso-design.md`): `Category.paid_by_user_id` (common `fixed_auto`/`fixed_amount` only, not `common_transfer`, a household member; « Paramètres avancés » folded in the category form; cleared when the type becomes `dynamic`; FK `SET NULL`). The charge stays in the need (equal-RAV split unchanged). `advance_for(common, user)` = Σ amounts it pays; `advances(plan)` (frozen in `ContributionShare.advance` at validation, option 1: never recomputed from the real debit); `transfers(plan)` = `to_transfers(shares, advances)` = ceil(share − advance), floor 0 — `member_status.amount` (+ `share`, `advance`), `due`, `contribution_for`, the snapshot, the transfers bar, the mail and the simulation all use transfers (`expected_contributions` keeps Σ shares). A payer posted on a dynamic category is ignored. Caps bound the transfer: `effective_caps` = cap + advance on the share. `advance_pending(common, user, y, m)` = planned − debits from the user's personal accounts classified on the category within the common month: added to the personal `common_transfer` remaining and subtracted in `member_cap`. Common `category_remaining` of a paid-by category = 0 once the month has a plan. `advance_locked(common, today)`: a validated plan for the current common month or later freezes payer and amount (`CategoryError`). Only the payer sees « part − charges payées directement ».
- Routes in `plan` blueprint: `/plan/<common>/contribution/force|validate|reopen`, `/plan/<common>/allocation/<cat>` (provision categories only; 404 for non-common pot, 400 otherwise).
- Privacy rule: nothing of a member's personal pot (salary, base, constrained charges and names, R, personal free money) appears in any page, fragment, e-mail, flash or HTML attribute; only each member's contribution, received and due. Guarded by `tests/test_privacy.py` (`test_common_plan_never_shows_partner_salary`, `test_validation_mail_has_no_salary`, `test_plan_page_never_shows_partner_cap_or_balance`, `test_simulation_never_shows_partner_figures`).

### Bank sync (Enable Banking, `bank_sync_service`)

- One `BankConnection` per user (own Enable Banking app id + RSA key, encrypted at rest with Fernet key env `BANK_SECRETS_KEY`; `secrets_service`). `BankAccountLink` maps a provider account to a `BankAccount` (new account, or attach to an existing accessible account without fingerprint; a known fingerprint always wins). A joint account may be linked by several members: only the `is_primary` link syncs, and the lowest-id non-orphaned non-primary link takes over only when the primary's connection is `expired`/`setup` (a primary in `error` is not replaced).
- Connection statuses: `active` and `error` are synced (`error` is retried by the daily job and the manual button); `expired` needs a reconnection (no sync); `setup` has no session yet. On reconnection, links are matched by provider uid, then by IBAN fingerprint (new uid is stored on the same link); links missing from the new session are `orphaned` (not synced, primary handed to the next eligible link, pending movements purged when no live link remains).
- `sync_connection` imports BOOK transactions via `import_service.ingest_movements` (dedupe by reference, auto-reconcile), replaces `PendingBankMovement` (PDNG, shown collapsed in pointage « À classer », not classifiable), stores balances. Sync window is per link (`BankAccountLink.last_synced_at` - 5 days); a link never synced starts the day after the latest `bank_date` of its account's existing bank operations (e.g. CSV history), else 90 days back. `BankConnection.last_sync_at` is informational. Auth error => status `expired`; other errors => `error` with a short generic `last_error` (never the exception text). Provider references longer than 50 chars are stored as `h:`+sha256.
- Always get a client through `bank_sync_service.get_client(connection)`; tests monkeypatch it with a fake client (see `tests/test_bank_sync.py`) — never call the real API in tests.
- `APP_BASE_URL` (optional) builds the link in expiry e-mails sent from scheduler jobs. Banner and « Synchroniser maintenant » only concern the viewer's own connection.

### HTMX pattern

Routes check `request.headers.get('HX-Request')` to decide between returning a full page or a template fragment (e.g. `dashboard/_category_list.html`) for in-place swaps. When adding an operation via HTMX, the route recomputes the budget month and re-renders the category list fragment rather than redirecting.

### Auth & multi-tenancy

Flask-Login based. Access rules live in `app/services/access_service.py` (`accessible_pots`, `can_access_pot`, `get_current_pot`, `pot_from_form_or_404`, `load_pot_object_or_404`):

- An inaccessible pot or pot-scoped object (other household, or someone else's personal pot) returns **404, never 403**, so existence is not leaked.
- The session's `current_pot_id` (set by `POST /pots/<id>/select`) only chooses what is *displayed*. **The pot of a write is never taken from the session alone**: derive it from the chosen object (category/account -> its pot) or from a hidden `pot_id` form field validated with `can_access_pot`.
- Budget and `income_start_day` are per pot; the dashboard shows the current pot only.

`Household.generate_invite()`/`is_invite_valid()` handle time-limited invite-code signup links; a joining user gets a personal pot.

Forgotten password: `password_reset_service` (stateless `itsdangerous` token signed with `SECRET_KEY`, salt `password-reset`, 1 h, single use because it embeds the tail of the current `password_hash`); routes `/mot-de-passe-oublie` (same neutral flash whether or not the e-mail exists; mail sent in a background thread so timing does not reveal accounts, joined under `app.testing`; SMTP errors logged, never raised; link built from `APP_BASE_URL` when set, against Host-header injection — set it in production) and `/reinitialiser/<token>` (logs in after reset); both redirect a logged-in user to the dashboard.

Production: `/register` is closed unless `ALLOW_REGISTRATION=true` (`auth.registration_open`; the first account of an empty DB is always allowed, invite links always work, closed = 404 and no link on the login page). `PROXY_FIX` (production) wraps the app in Werkzeug `ProxyFix` (one proxy, `X-Forwarded-For`/`-Proto`) so `_external` URLs are https; session/remember cookies are `Secure`.

### Migrations

Single squashed `migrations/versions/*_initial_schema.py`; name constraints explicitly (SQLite-portable). Money and ratio columns are `db.Double`, never `db.Float` (a 4-byte single-precision FLOAT on MariaDB: 37.97 became 37.970001; fixed by `e3f4a5b6c7d8`, guarded by `tests/test_money_precision.py`). `f4a5b6c7d8e9` adds the envelope plan/ceiling tables and drops `refloat_cut` (manual cuts not migrated); back up the DB before `flask db upgrade`. Gauges and the `money` filter compare/round to the cent. The pre-squash dev DB was backed up as `instance/tcf_dev.db.bak` (starting from an empty DB was approved).

### Scheduler jobs

Registered in `create_app()`, skipped when `app.testing` is true:
- `run_daily_alerts` — cron, daily 08:00
- `bank_sync_service.sync_all` — cron, daily 06:00 (every `active` or `error` bank connection)
- `bank_sync_service.check_expiries` — cron, daily 07:00 (e-mail 14 days before consent expiry)

Jobs run in-process: deploy with a **single gunicorn worker**, otherwise each worker would sync and e-mail.

## Design docs

`docs/superpowers/specs/` and `docs/superpowers/plans/` (kept locally, git-ignored — not published) contain the original design/implementation docs (in French) for major features — check these before making non-trivial changes to budget math, UI/UX conventions, or deployment, since they capture the "why" behind decisions like the carry_in freeze behavior above.
