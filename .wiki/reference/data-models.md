# Data models

The 360Ghar backend has 96 ORM tables across 22 model files, plus 100 enums in `app/models/enums.py`. This page maps the model inventory, the relationships between key entities, and the conventions that hold it all together.

Active contributors: Saksham, Ravi

## Model files

| File | Tables |
|---|---|
| `app/models/users.py` | `User`, `UserSearchHistory`, `UserSwipe` |
| `app/models/agents.py` | `AgentInteraction`, `Agent` |
| `app/models/properties.py` | `Property`, `PropertyImage`, `Amenity`, `PropertyAmenity`, `Visit` |
| `app/models/bookings.py` | `Booking` |
| `app/models/core.py` | `BugReport`, `Page`, `AppVersion`, `FAQ` |
| `app/models/blogs.py` | `BlogCategory`, `BlogTag`, `BlogPost`, `BlogPostCategory`, `BlogPostTag` |
| `app/models/content.py` | `ContentBlock`, `Locality`, `GeneratedImage` |
| `app/models/social.py` | `UserMatch`, `FlatmateSuperLikeUsage`, `UserBlock`, `UserReport`, `FlatmateProfileViewEvent`, `AppCatalog`, `MatchQnAAnswer` |
| `app/models/conversations.py` | `Conversation`, `ConversationParticipant`, `Message` |
| `app/models/leads.py` | `Lead` |
| `app/models/capture.py` | `CaptureSession`, `CaptureFrame` |
| `app/models/tours.py` | `Tour`, `Scene`, `Hotspot`, `TourAnalyticsEvent`, `AIJob`, `MediaFile`, `TourLocation`, `FloorPlan`, `CustomDomain`, `TourLike` |
| `app/models/tour_v2.py` | `TourWorld`, `PlanModel` |
| `app/models/tour_credits.py` | `TourEntitlement`, `AICreditLedger` |
| `app/models/pm_leases.py` | `Lease` |
| `app/models/pm_tenants.py` | `RentalApplicationForm`, `RentalApplication` |
| `app/models/pm_finance.py` | `RentCharge`, `RentPayment`, `Expense` |
| `app/models/pm_maintenance.py` | `MaintenanceRequest` |
| `app/models/pm_documents.py` | `Document` |
| `app/models/pm_inspections.py` | `InspectionChecklist` |
| `app/models/ai_conversations.py` | `AIConversation`, `AIConversationMessage` |
| `app/models/data_hub.py` | `CircleRate`, `ReraProject`, `BankAuction`, `AuctionAlert`, `AuctionAlertDelivery`, `BankRate`, `JamabandiCache`, `ZoningData`, `ColonyApproval`, `GazetteNotification`, `ReraComplaint`, `CourtAuction`, `NeighbourhoodScore`, `ScraperRun`, `SourceDocument`, `DataHubEvidenceAssertion`, `DataHubEntityRevision`, `ReraProjectProfile`, `ReraLandUsage`, `ReraProjectCost`, `ReraQuarterlyExpenditure`, `ReraProjectDocument`, `ReraStatutoryApproval`, `ReraProjectFacility`, `ReraProjectNoc`, `ReraProjectPerson`, `ReraProjectBankAccount`, `ReraProjectUnitConfig`, `ReraProjectSpecification`, `Developer`, `DeveloperScore`, `ProjectPriceHistory`, `MicroMarket`, `ProjectWatchlist`, `MarketPulseSnapshot` |

## Enums

`app/models/enums.py` (980 lines) defines 100 string enums, all inheriting from `(str, Enum)`. They are stored as `SQLEnum` columns with DB-level `CHECK` constraints. Notable families:

- **Property**: `PropertyType`, `PropertyPurpose`, `PropertyStatus`, `ImageCategory`, `ManagedPropertyStatus`
- **Booking/Visit**: `BookingStatus`, `PaymentStatus`, `VisitStatus`, `VisitContext`
- **Flatmates/Social**: `FlatmatesMode`, `FlatmatesProfileStatus`, `SwipeAction`, `SwipeTargetType`, `ConversationSource`, `ConversationStatus`, `UserMatchStatus`, `MessageType`, `ListingGenderPreference`, `ListingSharingType`, `UserReportReason`, `UserReportStatus`, `ListingModerationStatus`, `ModerationAction`, `ReportAction`
- **PM**: `LeaseStatus`, `RentalApplicationStatus`, `ApplicationFieldType`, `TenantStatus`, `RentChargeStatus`, `ExpenseCategory`, `MaintenanceCategory`, `MaintenanceUrgency`, `MaintenanceRequestStatus`, `WorkOrderStatus`, `DocumentType`, `InspectionType`
- **Tour PostgreSQL enums** include `TourStatus`, `TourVisibility`, `HotspotType` and `CaptureSessionStatus`.
- **Tours v2 PostgreSQL enums** include `SceneProvenance` (`camera_360`, `phone_stitch`, `rendered_from_plan`, `video_keyframe`, `ai_edited`, `ai_generated`), `TourSourceMode` (`capture`, `upload`, `video`, `floor_plan`, `mixed`, `map`), `TourModerationStatus` (`none`, `flagged`, `approved`, `rejected`), `HotspotAutoSource` (`geometry`, `llm`, `manual`), `WorldKind` (`splat`, `mesh`, `dollhouse`, `massing`, `exterior`), `WorldFormat` (`sog`, `spz`, `rad`, `glb`), `WorldStatus` (`pending`, `processing`, `ready`, `failed`), `WorldProvenance` (`video_capture`, `rendered_from_plan`, `map_data`, `ai_generated`, `uploaded`), `PlanSource` (`image`, `roomplan`, `video`, `panoramas`), `TourLocationSource` (`capture`, `exif`, `owner`), `AIJobQueue` (`cpu`, `gpu`)
- **Credit PostgreSQL enums** include `TourTier` (`free`, `agent`, `builder`, `team`), `CreditLedgerReason` (`monthly_grant`, `reserve`, `refund`, `adjust`)
- **String columns** hold `CustomDomainVerificationStatus`, `CustomDomainSSLStatus`, `AIJobStatus` and `AIJobType` (`analyze_scene`, `analyze_scenes`, `generate_description`, `generate_descriptions`, `generate_tour`, `optimize_tour`, `spatial_connect`, `analyze_floor_plan`, `suggest_hotspots`, `suggest_tour_hotspots`, `panorama_stitch`; tours v2 adds `pano_derive`, `tour_media_purge`, `pano_stitch_v3`, `floorplan_build`, `floorplan_render`, `video_to_tour`, `video_to_world`, `depth`, `blur`, `inpaint`, `pano_preprocess`).
- **API only** includes `TourModerationAction` (`flag`, `approve`, `reject`) and `TourUploadKind` (`pano_original`, `video`, `capture_log`, `floor_plan`, `roomplan`, `capture_frame`).
- **JSON only** includes `CaptureMode` and `CaptureTrackingBackend`. The latter adds `coremotion`, `game_rotation_vector` and `synthetic`.
- **Data Hub**: `ScraperStatus`, `AuctionSource`, `GazetteType`, `ComplaintNature`
- **Identity**: `UserRole`, `AuthMethod`, `AgentType`, `ExperienceLevel`, `AgentInteractionType`

Only the PostgreSQL enum groups above use native enum types through `db_enum(<Enum>, "<type name>")` in `app/core/database.py`. `docs/tours-v2.md` ("Schema v2") has their rules.

The `PG_FLATMATE_TYPES` constant `{PropertyType.pg, PropertyType.flatmate}` marks property types routed through the Flatmates module.

## Entity relationship diagram

```mermaid
erDiagram
    User ||--o{ Property : "owns"
    User ||--o{ Booking : "makes"
    User ||--o{ Visit : "schedules"
    User ||--o{ Tour : "creates"
    User ||--o{ UserSwipe : "swipes"
    User ||--o{ UserMatch : "matched as"
    User ||--o{ UserConversation : "participates"
    User ||--o{ Lease : "owns (owner_id)"
    User ||--o{ Lease : "rents (tenant_user_id)"
    User }o--|| Agent : "assigned to"

    Agent ||--o{ Visit : "assigned to"
    Agent ||--o{ AgentInteraction : "has"

    Property ||--o{ PropertyImage : "has"
    Property ||--o{ PropertyAmenity : "has"
    Property ||--o{ Visit : "host of"
    Property ||--o{ Booking : "host of"
    Property ||--o{ Lease : "subject of"
    Property ||--o{ Tour : "showcased by"
    Amenity ||--o{ PropertyAmenity : "via"

    UserConversation ||--o{ UserMessage : "contains"
    UserMatch ||--o{ MatchQnAAnswer : "has"
    UserMatch }o--|| UserConversation : "creates"

    Lease ||--o{ RentCharge : "generates"
    Lease ||--o{ MaintenanceRequest : "has"
    Lease ||--o{ InspectionChecklist : "has"
    RentCharge ||--o{ RentPayment : "paid by"

    Tour ||--o{ Scene : "contains"
    Scene ||--o{ Hotspot : "has"
    Tour ||--o{ TourAnalyticsEvent : "tracked by"
    Tour ||--o{ AIJob : "processed by"
    Tour ||--o{ CustomDomain : "served at"
    Tour ||--o{ TourWorld : "has 3D world"
    Tour ||--o{ PlanModel : "one per floor"
    User ||--o| TourEntitlement : "has credit tier"
    User ||--o{ AICreditLedger : "credit changes"
    AIJob ||--o{ AICreditLedger : "reserve, refund"
```

## Conventions

- **Base class**: all models inherit from `app.core.database.Base`.
- **Primary keys**: integer auto-incrementing for most tables; UUID strings for tour-related tables (`Tour`, `Scene`, `Hotspot`, `AIJob`, `TourWorld`, `PlanModel`, etc.) via `generate_uuid()` or `uuid4()`. `TourEntitlement` uses `user_id` as its key; `AICreditLedger` uses a `BigInteger` id.
- **Timestamps**: `created_at` with `server_default=func.now()`, `updated_at` with `onupdate=func.now()`. Both `DateTime(timezone=True)`.
- **Foreign keys**: `ON DELETE CASCADE` for ownership edges (user -> property -> visit). `ON DELETE SET NULL` for soft edges (agent assigned to a visit, tenant user on a lease). `ON DELETE RESTRICT` (default) where referential integrity must block deletion.
- **Enums**: `SQLEnum` columns with DB-level `CHECK` constraints. Some columns (e.g. `Visit.visit_context`) are stored as `String` with a CHECK constraint rather than `SQLEnum` for forward compatibility, typed via the enum at the Python layer.
- **Geospatial**: `Geography(Point, 4326)` from GeoAlchemy2 for the `Property` location. SQLite compile shims in `app/models/properties.py` make `Base.metadata.create_all` work in tests.
- **Full-text search**: a `tsvector` column `__ts_vector__` on `properties`, with indexes created by migrations.
- **Vector embeddings**: a separate `property_embeddings` table (pgvector) rather than a column on `properties`, synced by `app/vector/`.

## Seed data flag

The `is_seed_data` boolean column (default `false`, `server_default=text("false")`) exists on `users`, `agents`, and `properties`. Child tables do not have their own flag - they inherit "seedness" through FK joins to their parent. The `seed_data/02_clear_data.py` script uses this to scope deletions. See [background/pitfalls.md](../background/pitfalls.md).

## Migrations

SQL migrations live in `supabase/migrations/`. They are applied via `supabase db push` or `supabase db reset`. Lightweight DDL that cannot go through the Supabase CLI (enum value additions, column adds) is applied at startup by the lifespan - see [deployment.md](../deployment.md).

## Data Hub provenance

- `SourceDocument` stores authority/title, canonical source locator, jurisdiction, document type/language, license/reuse terms, dates, fetch/check times, content hash, and an optional restricted artifact reference. Source HTML/PDF/text is not stored in this table.
- `DataHubEvidenceAssertion` stores only allowlisted normalized values and structural page/table/row/column locators. Status is constrained to `unreviewed`, `accepted`, `rejected`, or `superseded`; method is constrained to `scrape`, `manual`, `ocr`, or `derived`. Reviewer IDs are private `users.id` references.
- `DataHubEntityRevision` stores an allowlisted normalized snapshot, SHA-256, changed fields, run/source references, and a stable per-entity revision number. A database trigger rejects updates/deletes; unchanged snapshots do not create revisions.
- Both assertions and revisions enforce exactly one typed FK to `rera_projects`, `zoning_data`, or `colony_approvals`. Historical target rows keep `last_checked_at` and `last_successful_run_id` null until checked.

## RERA project intelligence

One filing page per project (`view_project/project_preview_open/{portal_project_id}`) supplies these tables. Collection tables are replaced wholesale only after a filing parses in full, so a failed parse cannot leave a half-written filing. Every table carries a nullable `source_document_id` citing the filing it came from.

| Table | Holds |
|---|---|
| `rera_project_profiles` | 1:1 REP-I scalars: licensed land, land area, proposed/permissible FAR, towers, floors, units, units per acre, RERA received, construction start and proposed completion dates, launch and current price per sq ft, latitude/longitude, derived `stage` |
| `rera_land_usage` | Land-usage split, one row per particular, with area in sq m and acres plus share percentage |
| `rera_project_costs` | 1:1 cost breakdown: land, construction, infrastructure, other, total. The filing states lakhs; every stored amount is in rupees |
| `rera_quarterly_expenditure` | Seven-year quarterly expenditure per `category` (apartment or infrastructure), year, quarter, and particular. Only rows carrying all four quarters are stored |
| `rera_project_documents` | Uploaded documents, keyed by `ordinal` (position across both document tables), with upload date and view URL |
| `rera_statutory_approvals` | 1:1 LOI and licence numbers/dates, electric load, water/storm-water/sewerage availability, and a `plan_approvals` JSONB map of the plan-approval booleans |
| `rera_project_facilities` | Declared facility with its filed cost and status |
| `rera_project_nocs` | NOC row: facility, provider agency, approval state, reference |
| `rera_project_people` | Promoter-side people by `role` (chairman, managing director, director, authorised representative, licensee). **Only `pan_last4` is stored**; the rest of the identifier is discarded on ingest. Contact details are never serialized publicly |
| `rera_project_bank_accounts` | Designated collection account. Stored for reconciliation; `account_number` is excluded from every public response |
| `rera_project_unit_configs` | Apartment type with carpet/built-up/super built-up areas, carpet efficiency, unit count, towers, parkings, and filed price. Keyed by `ordinal` because one type can appear at two carpet areas |
| `rera_project_specifications` | Specification line with `scope` (`project` or `unit`), `unit_type` (`all` for project-wide), key, and value |

New first-class entities alongside them:

| Table | Holds |
|---|---|
| `developers` | One row per promoter slug: name, legal name, logo, website, CIN, summary, dossier markdown, founded year, listed flag, headquarters, geographies, plus `last_checked_at`/`last_successful_run_id` |
| `developer_scores` | 1:1 with a developer: the five pillar scores, weighted `total_score`, project/delivered/under-construction/complaint counts, and `computed_at` |
| `project_price_history` | One price point per project, quarter, unit type, and `source`. `filing` and `launch` points are filed figures; `derived` points are computed and marked as such |
| `micro_markets` | Named sub-market inside a city, unique on `(city, slug)`. `rera_projects.micro_market_id` points at it, and that link is what the read side scopes its statistics by |
| `project_watchlist` | A user's saved project with notes and `alert_prefs`, unique on `(user_id, rera_project_id)` |
| `market_pulse_snapshots` | One city's daily reading, unique on `(city, captured_on)`. Rows are the history; nothing is overwritten |

`project_watchlist`, `rera_project_people`, and `rera_project_bank_accounts` enable row level security with no policy, so PostgREST clients read no rows directly. The backend connects as the table owner and is unaffected.

`rera_projects` gained three things for this work. `slug` is the public URL key, unique via `idx_rera_projects_slug`; Postgres allows repeated NULLs in a unique index, so rows written before the column existed keep a null slug until a filing pass backfills it. `idx_rera_projects_portal_project_id` is a **partial** unique index on `raw_data ->> 'portal_project_id'`, and it is the conflict target for the portal-id scan. The key is the portal id rather than `rera_number` because a filing page states only the portal's pre-registration id and never the registration number; the index is partial so rows from other sources, which carry no portal id, stay unconstrained. Both indexes are declared on the model as well as in the migration, and `verify_schema_drift.py` checks unique indexes including partial ones — expression indexes are skipped on both sides, so the two cannot disagree about them.

`micro_market_id` is a nullable FK to `micro_markets` (`ON DELETE SET NULL`, indexed). It is what a micro-market's project count and average rate are scoped by. Scoping by `district` instead gave every micro-market in one district identical numbers under a different name. The value is written by `MicroMarketScraper` from the project's own filed location, and it is `NULL` when that address names no readable locality — the invariant is that the link always equals the derivation, so a refusal clears the link rather than leaving a stale one.

## Tours v2

Tours v2 adds five tables. The FK to the owning tour or user cascades on delete; the other FKs (`job_id`, `floor_plan_id`, `verified_by`, `granted_by`, `created_by`) set NULL. `Tour` has no ORM relationship to `tour_worlds` or `plan_models`, and services query them directly, so no async lazy load occurs.

| Table | Holds |
|---|---|
| `tour_worlds` (`TourWorld`) | A 3D world of a tour: `kind`, `format`, `url`, `transform_4x4` (16 numbers, row-major), `geo_anchor`, `splat_count`, `provenance`, `status` (default `pending`), `job_id` (FK `ai_jobs`, `ON DELETE SET NULL`) |
| `plan_models` (`PlanModel`) | The metric plan (walls, openings, rooms in metres) of one floor, unique on `(tour_id, floor_index)`: `floor_plan_id`, `source`, `plan` (JSON `tours360.plan-model/1`), `verified`, `verified_by`, `verified_at`. AI output stays unverified until a person confirms it |
| `tour_entitlements` (`TourEntitlement`) | 1:1 with a user (`user_id` is the key): `tier`, `monthly_grant` (NULL means the tier default), `granted_by` (NULL means the tier follows the user's role). Created lazily |
| `ai_credit_ledger` (`AICreditLedger`) | One credit change: `delta`, `reason`, `period` (UTC month, `YYYY-MM`), `job_id`, `note`, `created_by`. The balance is `SUM(delta)` over the rows of the current period. Partial unique indexes allow one `monthly_grant` for each user and period, and one row for each job and reason |

New columns on existing tables:

| Table | New columns |
|---|---|
| `tours` | `source_mode`, `storage_prefix` (random R2 key prefix, set once, unique when set), `moderation_status` (default `none`), `moderation_note`, `moderated_by`, `moderated_at`. `moderated_by` is a second FK to `users`, so `Tour.user` and `User.tours` name `user_id` in `foreign_keys` |
| `scenes` | `position_m`, `heading_deg`, `floor_index`, `room_key`, `assets` (server-written), `provenance`, `capture_meta` |
| `hotspots` | `auto_source` (set by the server; NULL on older rows, which clients treat as `manual`) |
| `ai_jobs` | The durable queue: `queue` (default `cpu`), `payload` (NULL marks a legacy row that never runs), `input_ref`, `attempts`, `max_attempts` (default 3), `run_after`, `lease_until`, `heartbeat_at`, `locked_by`, `external_id`, `cost_credits`, `gpu_seconds`, `gpu_cost_usd`. Partial indexes serve claim (`status = 'pending'`) and lease recovery (`status = 'processing'`) |
| `tour_locations` | `heading_deg`. P1 adds `source` (`TourLocationSource`), `accuracy_m` and `heading_accuracy_deg` |
| `capture_sessions` | P1: `capture_meta` (7800-byte limit together with `device_info` on create), `processing` (server data of complete), `created_tour` (default `false`) |
| `capture_frames` | P1: `r2_key` (private R2 key of a `capture_frame` upload) |

The migrations are `20261216000000_tours_v2_schema.sql`, `20261216000100_tours_v2_queue_and_credits.sql`, `20261217000000_plan_model_source_panoramas.sql` and `20261217000100_tours_v2_p1_capture_and_location.sql`. All are additive. `docs/tours-v2.md` ("Schema v2", "Job queue" and "Credits and quotas") has the column rules and the enum values.

## Capture and retry records

`TourRequestKey` in `app/models/tour_v2.py` maps `tour_request_keys`.
Migration `20261217000200_tour_request_keys.sql` adds scoped key and
request digests, the owner, resource ID and creation time. Only the API
writes receipts. A hard user delete removes them.

`capture_sessions` stores `capture_meta`, `processing` and `created_tour`.
`capture_frames.r2_key` names a private upload. `tour_locations` stores
`heading_deg`, `accuracy_m`, `heading_accuracy_deg` and `source`
(`TourLocationSource` with `capture`, `exif` or `owner`). Owner changes
take precedence. `PlanSource` includes `panoramas`. The string job type
includes `pano_preprocess`. See `docs/tours-v2.md` for all values.

## Phase 2 publication and revocation

Migration `20261218000000_tour_publication.sql` adds private release state and a purge recheck index to tours. Recipient requests are unique per tour and request UUID. Share opens have a composite primary key on link and session digest. Both new tables use RLS.

## Tour media release readiness

Owner tour payloads expose the derived `media_release_ready` flag without returning the private media manifest. It reports release prerequisites only. Playback still depends on publication, access and media validation.
