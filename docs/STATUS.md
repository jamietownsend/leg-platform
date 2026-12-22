# Project Status, Scope and Rules

English entry point for developers and agents: current status, next steps, deployment gates and the binding documents. The public overview in German is `README.md` (D-151).

Web application for local electricity communities (German: "lokale Elektrizitätsgemeinschaft", LEG) in Switzerland.

Initiated by the LEG Ittigen, developed neutrally. Other municipalities run their own, independent instance from the same code base with their own configuration (`docs/DECISIONS.md`, D-013, D-014). References to Ittigen mean the initiating instance.

## Project Goal

The first phase creates a secure, extensible foundation. LEG domain functions, billing and financial functions are not part of it.

## Technology Direction

* Python, Django, MariaDB (minimum 10.11, used 12.3 LTS; MySQL not supported; D-002, D-030). Tabler (responsive; `docs/DESIGN.md`). Django admin for system administration.
* Email: Microsoft Graph, configured in the Django admin, or SMTP with the connection in the environment (D-143). Login: email address with password, or passkey (D-106).
* Two-factor: authenticator app (TOTP), mandatory for staff users and system administrators.
* Environments: local, stage, production. Hosting of the Ittigen instance: Infomaniak "VPS Lite 1" (owner, 2026-10-11, D-008); other hosting details open.
* One independent instance per municipality. Minimum versions only: as old as possible while still receiving vendor security updates (D-015).
* Software and documentation in English; only `README.md` is the public overview in German (D-151). User interface: Swiss German (`de-ch`, no "ß") by default; French, Italian and English can be chosen (D-056).

## Binding Rules

1. `CONDUCT.md`: protected rules of conduct for all AI agents ("don't be evil").
2. `AGENTS.md`: shared development rules, language rules, fact-based work without assumptions.
3. `CLAUDE.md`: entry point for Claude Code.
4. `docs/SECURITY.md`: binding security policy.
5. `docs/PROJECT.md`: scope. `docs/ACCEPTANCE.md`: acceptance criteria.
6. `docs/DECISIONS.md`: all decisions with sources.
7. `docs/DESIGN.md`: binding design language (D-024).
8. `docs/CODEMAP.md`: what is where, where to change what, conventions, test map. With `CONDUCT.md` and `AGENTS.md` it is the fixed reading core of every agent.

`AGENTS.md`, section 1, has the topic index that tells which documents a task needs.

## Operation Documents

* `docs/STARTUP.md`: start, check, use and stop the local environment (Windows, PowerShell); test commands; troubleshooting.
* `docs/DEPLOYMENT.md`: entry point for "deploy to stage" and "deploy to production" (section 0.5), instance record, update procedure, one-time VPS installation (D-053, D-064). Production needs explicit release approval.
* `docs/INSTALLATION.md`: configuration variables, local MariaDB setup, Microsoft Graph steps, address directory.
* `docs/OPERATIONS.md`: roles, rules, CI, step list for stage and production.

Address catalogue startup (D-075/D-076): missing or changed SQLite schemas are rebuilt from disposable public data and an official import is queued, without a startup download. Until a successful import, address validation and suggestions are unavailable; application and MariaDB data is never reset. Recovery: `docs/INSTALLATION.md`, "Address Directory".

## First Phase

Scope: `docs/PROJECT.md` (login page as entry point, registration, login protection, two-factor, profile, account lifecycle, user and role management, Microsoft Graph, security logging, instance configuration, mobile use).

## Not Part of the First Phase

* LEGs as entities and all domain functions (phase 2, D-077; see "Current Status").
* Billing, invoicing, electricity cost calculation, productive financial processes, bank file processing, payouts.
* Multi-tenancy; languages beyond Swiss German, French, Italian and English; public home page and aggregated figures (D-025).

## Licence

BSD 3-Clause License (`LICENSE`), the same as Django (D-029). Dependencies are installed separately and keep their own licences (`mysqlclient`: GPL-2.0-or-later); all are listed in `docs/THIRD_PARTY_LICENSES.md`.

## Current Status

**Current state.**

* Phase 1 is built: login and entry pages, the frame with start page and task tiles, three-step registration, the profile in cards, address suggestions, security notifications, portal settings, error pages, grouped administration.
* Passkeys (D-106) are always enabled: registration with choice of sign-in method, username-free sign-in, management, method changes, recovery. One active passkey suffices for every access level.
* Phase 2: the management area "Verwaltung" for staff (locations, metering points, LEGs, persons, overview, PDF printing, "Person anlegen", support dialogs), open to every active staff user with a completed second factor (D-086).
* Onboarding (D-103 to D-105, D-109, D-113): staff side (queues, list "Vorgänge", list "Verträge", reminders and deadlines) and customer side (menu, start page, page "Gebäude", registration wizard, contract page, deregistration pages, profile cards). Staff accounts and system administrators take part like every account; the staff area opens in a second browser tab (D-113).
* Neighbourhood (D-123): deferred ("later"); the non-working page and its implementation were removed at the owner's request on 2026-10-31. `docs/NACHBARSCHAFT.md` records the failed attempt for learning only, not an implementation assignment.
* Published vulnerabilities (D-145): hourly check of the installed packages against OSV.dev with mails to the address of the log notice, the page "Security updates" with the kill switch for system administrators, the optional automatic lock for exploited vulnerabilities without an update (default off), unlock only on the server (`sudo leg-unlock`); the automatic patch update with rollback (12.7). The root units are **unverified on a server** (`docs/DEPLOYMENT.md` 12.6, 12.7, V70 to V79).
* Imprint and privacy notice are not part of the portal. The portal only links their two addresses (portal settings); the operator maintains the texts (D-022, D-074; `docs/DEPLOYMENT.md`, section 14).
* **Not formally accepted.** `docs/ACCEPTANCE.md` is ticked only for what was verified on a real system. Automated server tests cover the staff pages, the deregistration pages and the new profile cards; they are not verified in a real browser. Customer pages: rendered in Edge, not on a real phone.

**Not built (deliberately open):** "Anmeldung starten" and "Abmeldung starten" by staff for a customer (owner design `vorgaenge/VORGABEN.md` section 9; no services), change of the login address by staff (D-081, D-087 item 10), billing, Mitteilungen, Standorte, Rechnungen, Energie (menu entries marked "später", WL-27), proof of work for the mail forms (ALTCHA, D-069), address suggestions on the account page of the administration (D-069), notification of system administrators when the portal addresses change (D-073).

**Open, by who acts.**

* **Owner:**
  * the human review of the security-critical changes (D-019): second factor, reset, account lifecycle, administration, stage equal to production (D-070), logo upload and the right to change the portal settings (D-073), the access rule of the management area (D-086), passkeys;
  * D-106 acceptance (`docs/ACCEPTANCE.md`, section 3): genuine username-free and backup-only browser sign-in, authenticated profile walkthrough, independent security review. Do not deploy before;
  * decisions from the onboarding work (D-103 to D-105): buildings shared by all customers of one EGID (each sees only the own metering points); the deregistration page shows no computed date (D-127); contract re-acceptance after a new version; mails for completion and confirmed dates (none are sent); the terms "Anmeldung"/"Abmeldung" in French and Italian ("demande", "richiesta", "désinscription", "uscita"); the two menu entries "Vertrag" and "Gesellschaftsvertrag" for one page; the legal reading of "four months to month end" and of the click acceptance of the contract (`RECHERCHE-VERTRAG-DIGITAL.md`, Frage 22);
  * the privacy notice of the operator must name the swisstopo request (S-4 in `docs/SERVICES.md`).
* **Operator (Infomaniak, D-074):**
  * confirm the legal points of the retention flag: version of the OR in force, that the instance operator is obliged under Art. 957, the date from which an account may be deleted again (D-086 item 2);
  * the verification on a real system (below).

**Verification on a real system** (not possible on the development machine).

* Inspect and record the existing stage setup (D-064). Every step of `docs/DEPLOYMENT.md` during the initial setup.
* The configured delivery (Graph or SMTP) with real credentials. Then open one link mail in Outlook, Apple Mail, Gmail and a Swiss webmail and click the link (D-069).
* Address directory: a real import (time, file size, `StateDirectory=`, file modes) and the query plans of the lookup (`docs/DEPLOYMENT.md` section 10.2). The file is about 1.0 GB for about 3.3 million addresses (measured 2026-12-22 with the lookup tables, without PV plants, after `addresses.0029` and a `VACUUM`; D-149). Not measured on a server: the bounds of the approximate address search (at most 20,000 streets, `APPROXIMATE_STREET_LIMIT` in `leg_platform/addresses/services.py`; 300 comparisons; 0.25 s; threshold 0.75). `AXES_IPWARE_PROXY_COUNT` must be correct (`docs/INSTALLATION.md`).
* Real host: HTTPS, HSTS, cookies, request body limits including the `3m` logo upload and the `10496k` contract upload locations, proxy and client IP check (F-1 in `docs/DEPLOYMENT.md`; ASGI needs the proxy body limit, D-052), supervised services and the scheduler (D-008).
* Real phones, browsers and screen readers (WCAG 2.2 AA is not established by automated tests); an SVG logo with style attributes under the sandbox policy; the live colour preview under the CSP; the portal settings at 375 px (D-073).
* The automatic first start (D-076): `leg-setup@<instance>.service` (`manage.py setup_instance`) on a real server with an **empty** MariaDB database and only the environment file; the unit runs once per boot (or after it was stopped in the update, 12.3) and a restart of the web service does not run it again (`docs/DEPLOYMENT.md`, section 8.0, V3a, V4a, V4c); the start lock refuses web, mail, importer and scheduled tasks while a migration is pending (8.1, V4d). The backup units as the system user `leg-backup` with the read-only account and the switch of an existing server (`docs/DEPLOYMENT.md` 12.2, D-119). The first login forces password change and second factor; the password line is removed afterwards. Not run on a real server yet.

**Rule for developers:**

* A new admin URL is wrapped with `admin_site.admin_view()` (the route walk test fails otherwise).
* A new management URL (`/management/`) uses `ManagementAccessMixin` or `@management_view` from `leg_platform/management/access.py` (route walk test `leg_platform/management/tests/test_access.py`). There is no permission to name (D-086). A new page adds one line to `leg_platform/management/navigation.py`.

**Deployment gates.** No stage or production instance is deployed before:

1. The configured email delivery, Microsoft Graph or SMTP (D-143), is tested with real credentials (a real test send). With Graph the application is restricted to the sender mailbox (D-006, D-028); with SMTP a dedicated portal mailbox with an app password is used, and either the credential is submission-only (no mailbox or IMAP access) or it is verified that the provider keeps no sent copy or a server-side rule deletes it permanently at once, not to Trash, verified by the operator (D-143). For both, the sender mailbox rule of D-143 is met (`docs/INSTALLATION.md`, "SMTP sender"). Stage delivers like production, without a recipient restriction (D-070).
2. The owner's human review of the second-factor, reset, lifecycle and administration changes (D-019) and a passed CI run of the current code on both jobs.
3. HTTPS, secure cookies, HSTS and a request body size limit of the web server are confirmed on the real host (`docs/INSTALLATION.md`, D-052).
4. Token-bearing URLs stay redacted from request logs (`leg_platform/log_filters.py` covers the registration, password reset, second factor removal and email change links); repeat for every further token URL (`docs/SECURITY.md`, section 10).
5. The worker `process_mail_queue --loop` and the import worker `process_import_queue --loop` run as supervised services (both with the settings of the application, D-075), and `run_scheduled_tasks` is scheduled (D-008, D-037, D-038, D-041, D-052).
