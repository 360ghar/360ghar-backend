# 360Ghar Data Seeding System

Three-category architecture for populating the 360Ghar database with realistic data across all modules (Real Estate, 360 Tours, Stays, Property Management, Flatmates, Data Hub, Blog, AI Agent).

## Categories

| Category | Directory | Source | Committed | Editable |
|----------|-----------|--------|-----------|----------|
| **1. Hardcoded** | `hardcoded/` | Team-curated (local) | No | Yes — JSON |
| **2. Seed** | `seed/` | Generated locally | No | Yes — JSON |
| **3. Generated** | `generated/` | Simulated activity | No (gitignored) | No |

### Category 1: Hardcoded
Team accounts, real property listings, amenity catalog, FAQs, pages, blog taxonomy, lifestyle catalogs. **Never overwritten by generators.**

### Category 2: Seed
Synthetic but realistic data across ALL modules: users, properties, tours, PM leases/rent/maintenance, bookings, blog posts, data hub (circle rates, RERA, auctions, zoning, bank rates), and more. Regenerate it locally after setting up the curated catalog.

Example bug reports load only on loopback databases in development or test. New examples carry the `seed` tag and repeated loads skip matching examples. See [customer operations](../docs/customer-operations.md).

### Category 3: Generated
Simulated user activity: swipes, matches, conversations, messages, visits, analytics, AI conversations, search history. Generated fresh each run from IDs in categories 1 & 2.

## Check seed contracts in a clean checkout

Run this from the repository root. The ORM loads settings during test collection. These dummy values let the checks run without a database or a Supabase account.

```bash
DATABASE_URL='postgresql+psycopg://test:test@127.0.0.1:1/test' \
SUPABASE_URL='https://supabase.example.test' \
SUPABASE_PUBLISHABLE_KEY='mock_key_for_testing' \
SUPABASE_SECRET_KEY='mock_secret_key_for_testing' \
uv run --frozen --extra dev pytest --noconftest -q tests/unit/test_seed_data_shape.py
```

The five checks run both generators against fictional records from `tests/fixtures/seed_inputs/` in a temporary directory. Each generator runs in its own process with a fixed clock. The tests check users, auction alerts, app versions and rental application statuses. They also validate each corresponding local JSON file present, even in a partial catalog. An empty or malformed file fails the check.

## Quick Start

The loader requires the team's local catalog under `hardcoded/`. The tests never copy records there. Keep curated accounts and listings outside version control.

```bash
# 1. Load all data from an existing local catalog
uv run python seed_data/01_load_all.py

# 2. Or load selectively
uv run python seed_data/01_load_all.py --only hardcoded,seed
uv run python seed_data/01_load_all.py --only hardcoded
uv run python seed_data/01_load_all.py --skip-media
uv run python seed_data/01_load_all.py --dry-run         # Validate schemas without DB writes

# 3. Regenerate local seed and activity JSON if needed
uv run python seed_data/01_load_all.py --regenerate
```

## Adding Your Data

### Team Accounts (hardcoded/01_users.json)
Edit the file to add your team members. Fill `supabase_user_id` after creating Supabase Auth users. The loader auto-generates placeholder IDs if needed.

### Real properties
Add each listing under `hardcoded/properties/<slug>/property.json`. Use a slug starting with `00`, such as `00123`, so the loader and generators find it. Include a `property` object with a unique `title`, description, address and pricing, plus an `images` array referencing files in the listing's `listing_images/` directory. The bulk loader assigns its default owner. Generated activity uses the titles from these directories.

`hardcoded/04_properties.json` holds separate examples that identify their owner by email using `owner_ref`.

### Media Files
Place images in `seed/media/` following the folder structure:
```
seed/media/
├── avatars/          # user_01.webp, user_02.webp, ...
├── properties/       # prop_001/exterior.webp, prop_001/living_room.webp, ...
├── tours/            # tour_001_scene_01.webp, ...
├── blogs/            # blog_cover_01.webp, ...
├── documents/        # lease_agreement_sample.pdf, ...
└── floor_plans/      # floor_plan_01.webp, ...
```

The media loader uploads these to Cloudinary and resolves `media/` references in JSON to real Cloudinary URLs.

## Commands

| Command | Description |
|---------|-------------|
| `uv run python seed_data/01_load_all.py` | Load all locally configured data |
| `uv run python seed_data/01_load_all.py --regenerate` | Re-generate JSON from generators, then load |
| `uv run python seed_data/01_load_all.py --only hardcoded` | Only team-curated data |
| `uv run python seed_data/01_load_all.py --only hardcoded,seed` | Skip generated activity |
| `uv run python seed_data/01_load_all.py --only media` | Upload media files only |
| `uv run python seed_data/01_load_all.py --dry-run` | Validate schemas without DB writes (exits non-zero on errors) |
| `uv run python seed_data/01_load_all.py --skip-media` | Skip media upload |
| `uv run python seed_data/02_clear_data.py --confirm` | Wipe seed data |
| `uv run python seed_data/02_clear_data.py --confirm --force` | Wipe seed data, skip Cloudinary cleanup |

## Module Coverage

| Module | Models | Hardcoded | Seed | Generated |
|--------|--------|-----------|------|-----------|
| Core (Real Estate) | User, Agent, Property, Amenity, Visit, Swipe | Users, Agents, Properties, Amenities | Users, Agents, Properties, Images, Visits | Swipes, Visits, Agent Interactions, Search History |
| 360 Stays | Booking | — | Bookings | — |
| 360 Tours | Tour, Scene, Hotspot, AIJob, MediaFile, FloorPlan, TourBranding, TourLocation | — | Tours, Scenes, Hotspots, FloorPlans, Branding, MediaFiles, AIJobs | Tour Analytics |
| Property Management | Lease, RentCharge, RentPayment, Expense, Maintenance, Document, Inspection, RentalApplication | — | All PM entities | — |
| Flatmates | UserMatch, Conversation, Message, Block, Report, ProfileView, SuperLike, MatchQnA | Lifestyle Catalogs | — | Matches, Conversations, Messages, Blocks, Reports, Profile Views, Super Likes, QnA |
| Blog | BlogPost, BlogCategory, BlogTag | Categories, Tags | Blog Posts | — |
| Data Hub | CircleRate, ReraProject, BankAuction, CourtAuction, Gazette, Zoning, Colony, BankRate, NeighbourhoodScore, etc. | — | All Data Hub entities | Auction Alerts |
| AI Agent | AIConversation, AIConversationMessage | — | — | AI Conversations |
| CMS | FAQ, Page, AppVersion, BugReport | FAQs, Pages, AppVersions | Bug Reports | — |

## ID Resolution

JSON files use natural keys (email, phone, name, title) as references. The loader resolves these to actual DB IDs at insert time via the shared `IDMap`.

For example, `owner_ref: "owner@example.test"` resolves to the ID of that account at load time.

## Regenerating Data

```bash
# Regenerate Category 2 (overwrites seed/*.json)
uv run python seed_data/generators/01_generate_seed_data.py

# Regenerate Category 3 (overwrites generated/*.json)
uv run python seed_data/generators/02_generate_activity.py

# With different random seed
uv run python -c "import importlib; importlib.import_module('seed_data.generators.02_generate_activity').main(seed=123)"
```

## Backward Compatibility

The existing `populate_data/` system is preserved and still works. This new system is a separate, more comprehensive replacement.
