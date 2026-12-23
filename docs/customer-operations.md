# Customer operations

## Rollout

1. Review the tracking purpose, access list, retention period and disclosures before enabling collection in a live environment. Verify the existing schema includes `maintenance_requests`, `tour_analytics_events`, `flatmate_profile_view_events` and all core marketplace tables.
2. Apply `20261223000000_customer_operations.sql` with the repository migration runner before releasing the API. Run it against staging first. The API database principal must be able to use the service-only tables and views with RLS enabled. Browser and mobile clients use the API. Never grant direct client access.
3. Deploy the backend, then the portal and clients. Check `GET /api/v1/customers/access`, the dashboard and a test customer. Validate production-scale query plans and response times before enabling broad usage. Directory and reporting views aggregate live historical data and can be expensive on large datasets.
4. Enable callback automation only after reviewing staffing. To roll back, disable automation, revert the clients and API, then remove the preference trigger if necessary. Retain history according to the approved data policy.
5. Run `uv run pytest -q tests/integration/test_customer_operations.py` only against the disposable local test database. Test fixtures recreate its application tables.

## Permissions and actions

The API requires an active admin for every customer route except the authenticated event writer. User and agent identities cannot select an event owner. The directory excludes staff and seeded accounts. The existing Users page remains available for account management.

Set `CRM_ROLES` to a JSON object such as `{"12":"super","18":"support","20":"reader"}`. With an empty object, existing admins have full CRM actions. Once configured, an unlisted admin has read-only CRM access. These roles constrain the CRM and accompanying status and assignment checks. They do not grant or remove the admin's existing rights across other product modules. Do not promote someone to platform admin solely to give CRM access.

| Role | CRM actions |
| --- | --- |
| reader | Read CRM records |
| analyst | Read and export selected directory fields |
| support | Notes, tasks, tags, stage and intent |
| sales | Support plus assignment, marketing dispatch and AI briefs |
| operations | Sales plus suspension, reactivation and refresh token revocation |
| super | All CRM actions |

Select up to 50 customer records at a time. The server locks and validates the selected customers before changes, records the operator, timestamp, reason and value, and commits CRM changes together. Marketing sends record a request before dispatch and follow the dispatcher consent checks and the configured daily and weekly promotion caps shared by CRM and scheduled campaign requests. Check dispatch results before retrying. Export downloads selected directory fields as JSON after logging the request. CRM history is tied to the customer and cascades on deletion. The audit view covers CRM operations only. The standard account anonymization flow scrubs CRM actions and events. A confirmed single-customer revocation records a request and calls the existing Supabase global logout service. Access tokens can remain valid until expiry. The CRM Task form offers identity, deletion and access review templates. Submitting one records an internal task through `POST /customers/actions`. Complete identity and privacy checks before using the established account workflows.

`CRM_CALLBACK_HOURS` schedules an internal task after a signed-in callback. Set it to 0 to disable. `CRM_BALANCE_CALLBACKS=true` assigns an available agent with the lowest current user count when feasible. Neither automation sends messages. Guest leads remain accessible separately and never merge by phone number.

## Reading the dashboard

- Active means at least one recorded non-CRM activity within the rolling period. Returning means active with a signup before the period. The chart divides the period into 14 equal intervals. Each bar counts distinct customers within its interval. Period deltas are absolute counts.
- The timeline combines stored records with new authenticated events. A visit or booking entry shows the record creation time and its current status. Swipes represent retained state. The feed refreshes every minute on its first page. Source attribution before instrumentation is unknown.
- Each web client captures allowlisted UTM labels, referral code and landing category in tab storage for up to 30 minutes, then sends them on authenticated profile or gate load in production. Do Not Track and Global Privacy Control disable this path. Native apps retain supported deep-link labels in memory until the next measured event or expiry. Ghar uses its existing release analytics setting. Tours and Flatmates release builds can disable this with `--dart-define=CUSTOMER_ANALYTICS=false`. These events are untrusted hints. No install attribution provider is included.
- Duplicate session events with matching product, platform, campaign and source are suppressed for 30 minutes. Other duplicate events use a one-minute window. The server caps accepted client events at 120 per account per hour. Deleting a user cascades events. No automatic expiry job is installed.
- The score is clamped to 0–100. It awards onboarding, a callback and visit within 30 days, and up to four distinct recently liked properties. Inactivity beyond 30 days reduces points. Operators can change the singleton `customer_weights` row. Priority requires at least 20 points, no agent and an open stage. This is a heuristic. Historical visit rates require at least 30 other customers with the same current intent and 30 days of observation.
- Reports group new customers by their current attributes. The ordered signup funnel requires a callback, then a visit creation, then a recorded conversion. Retention uses days 2, 8–14 and 31–60 after signup for daily, weekly and monthly reporting. The signup forecast uses a four-week moving average and reports mean absolute error from the four latest one-week predictions. It requires eight weeks of history, 40 signups and six active weeks. Supply comparisons use exact city labels. Booking value uses booking creation time and current payment status. Response times use the next recorded interaction, grouped by current assigned agent.
- On-demand AI briefs send aggregate activity counts, onboarding flag, stage and score to the configured Agnes text model. Keep the capability restricted to authorized staff. No name, number, notes or raw searches are included. Model output is advisory.

## Staff Operations

Apply `20261223000100_operations.sql` immediately after the CRM migration and before releasing the API and portal. The migration creates service-only tables and views, and records future authentication changes, listing prices and statuses. It does not reconstruct historical logins or prices. Run the migration against a staging database with every product schema present. Check the role used by the API can read and write the RLS-protected tables. Validate the new queries at expected production volume, particularly the live cross-product inbox and directory aggregates.

Open `/operations` from the portal. The active backend user controls access. Agents see their own active agent profile, assigned customers, properties assigned through their owners and scoped work. The API overrides the agent filter. An agent may record contact, create and escalate work, shortlist listings for assigned customers, complete tasks and set their availability. Assign a customer before delegating a customer task to an agent.

Admins have core operations, product feeds, team and listing review by default. A trusted admin with an internal ID in `OPS_SUPER_ADMIN_IDS` can change Operations modules for other admins, configure deadlines and thresholds, inspect system activity and read the Operations audit. Configure this environment variable as a JSON array, for example `[12]` only if account 12 is trusted. An empty list gives nobody super-admin privileges. The existing admin role and permissions in separate product APIs are unchanged. CRM grants continue to control customer work and export. Restrict both systems before onboarding staff.

- The summary shows live pending work, overdue items, outstanding callbacks, upcoming visits, new accounts and new listings. Date filters use India time. The calendar begins today unless a start date is supplied.
- The listing quality decision, staff shortlist and payment review are internal records. Publication, refunds and money transfers remain separate. An approval or payment review needs a different reviewer. Payment review additionally requires finance access.
- Finance totals use booking creation dates, settled rent by payment date, expenses by expense date and overdue rent by due date. They are operational figures. Reconcile payments using the underlying ledgers.
- The locality map suppresses coordinates for groups with fewer than three geocoded listings. Location averages are rounded. Property and customer matching uses city, purpose and recorded budget bounds.
- The assistant ranks pending queues. With Agnes configured, the optional summary sends grouped counts and controlled category names. Staff reasons, customer records and uploaded images stay out of that prompt.
- Campaign delivery defaults off. Enable only after confirming consent, staff grants and scheduler operation. A second authorized operator must approve before the scheduled time. The worker selects at most 100 active customers per campaign, prioritizing recent activity. The dispatcher applies marketing preferences. Processed counts describe dispatch processing, not delivery confirmation. Disable scheduling and review outstanding campaigns before rollback.
- Verify with `uv run pytest -q tests/integration/test_customer_operations.py tests/integration/test_operations.py` on the disposable test database. The scheduler test replaces notification delivery with a mock. Browser coverage lives in the portal's `tests/browser/portal.spec.ts`.
Set `CRM_EVENTS_ENABLED=false` to discard incoming client telemetry without affecting authentication or historical reporting. The default is true.

Set `DESIGN_EVENTS_ENABLED=false` to disable Design Studio outcome logging. It defaults to true.
Assigned work follows the current customer or listing owner’s agent. If those assignments disagree, an admin must reconcile them. A callback leaves the inbox when staff log contact from that callback. Unrelated contacts remain separate.
The worker marks dispatches interrupted for at least one hour as Needs review. Reconcile the campaign ID against reserved customer actions and provider logs before any manual follow-up. A reservation alone does not confirm delivery. The worker never automatically replays uncertain sends.

## Sample support tickets

The Category 2 loader reads three examples from `31_bug_reports.json`. It inserts them only in development or test with a loopback database URL (`localhost`, `127.0.0.1` or `::1`). The configured and bound URLs must both be local and cannot contain host, hostaddr or service overrides. A skipped count on hosted databases is expected. A transaction lock serializes concurrent example loads. New examples require a seed user. The loader links them to that user for local cleanup, tags them with `seed` and skips examples with the same source, title and description linked to any seed user or no user. Reruns preserve previous triage and leave historical duplicates untouched. This restriction applies only to the example tickets. Never run seed scripts against production.
