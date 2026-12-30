# Ghar Core

Active contributors: Saksham, Ravi

Ghar Core is the property marketplace at the heart of 360 Ghar: listing, discovering, swiping, visiting, and coordinating with agents. It combines PostGIS geospatial radius search, PostgreSQL full-text search (`__ts_vector__`), and pgvector hybrid semantic scoring, all surfaced through cursor-paginated REST endpoints. Every list returns `CursorPage[T]` (`items`, `next_cursor`, `has_more`, `limit`, `total`). A cursor is bound to the request filters.

## Seed contract tests

`tests/unit/test_seed_data_shape.py` runs the two seed generators in a temporary workspace with synthetic catalog inputs. It also checks every local copy of the five source files that is present. The loader continues to require its local catalog. See [the seed guide](https://github.com/360ghar/360ghar-backend/blob/main/seed_data/README.md).

## Directory layout

```
app/api/api_v1/endpoints/
├── properties.py          # list, get, create, update, delete, /me, recommendations
├── swipes.py              # swipe, history, toggle, batch unswipe
├── visits.py              # schedule, list, reschedule, cancel, complete
└── agents.py              # agent CRUD, assignment, workload, system stats
app/services/
├── property/
│   ├── crud.py            # create/get/update/delete + keyset paginated list_user_properties
│   ├── keyset.py          # keyset predicate and cursor key checks for every property sort
│   ├── search.py          # unified search: geo + FTS + pgvector hybrid
│   ├── recommendations.py # available-property recs with anon cache
│   └── helpers.py         # build_location_wkt, listing contract validation
├── visibility.py          # viewer identity, owner contact masking, listing_preferences allowlist
├── swipe.py               # record_swipe, history, toggle, batch remove
├── visit.py               # visit CRUD + flatmate-meeting context validation
└── agent/                 # crud, analytics, interactions submodules
app/repositories/
├── property_repository.py
└── property_query_builder.py
app/models/
├── properties.py          # Property, PropertyImage, Amenity, PropertyAmenity, Visit
└── users.py               # User, UserSwipe, Agent
```

## Key abstractions

| Abstraction | File | Role |
|---|---|---|
| `get_unified_properties_optimized` | `app/services/property/search.py` | Single entrypoint for list/search/semantic with geo + FTS + vector hybrid scoring |
| `VECTOR_WEIGHT` / `TEXT_WEIGHT` | `app/services/property/search.py` | Hybrid relevance weights (0.6 / 0.4) |
| `list_user_properties` | `app/services/property/crud.py` | Keyset cursor pagination on `(created_at, id)` for `/properties/me` |
| `keyset_after` / `read_cursor_key` | `app/services/property/keyset.py` | Keyset predicate for any sort key list, then id. Rejects a cursor whose shape, value types or ranges do not match the sort, and a cursor with no key (400 INVALID_CURSOR) |
| `mask_owner_contact` / `mask_listing_preferences` | `app/services/visibility.py` | Per-viewer owner contact and moderator-key masking. Runs on every listing response, cache hits included |
| `get_property_recommendations` | `app/services/property/recommendations.py` | Keyset recommendations (`CursorPage`). The sort keys are the same for every viewer. Anonymous first page cached for 24h |
| `record_swipe` | `app/services/swipe.py` | Idempotent swipe upsert + like-count increment |
| `create_visit` | `app/services/visit.py` | Visit scheduling with flatmate-meeting context validation |
| `PropertyRepository` | `app/repositories/property_repository.py` | Reusable query builder for property filters |
| `keyset_filter` / `keyset_payload` | `app/schemas/pagination.py` | Cursor encode/decode helpers shared across paginated endpoints |

## How it works

Discovery flows through one optimised query in `search.py`. Location filters compile to `ST_SetSRID(ST_MakePoint(lng, lat), 4326)` and use `ST_DWithin(location, point, radius_m)` for index-backed radius filtering, with `ST_Distance / 1000` projected as `distance_km` for ordering. Text filters go through the property's `__ts_vector__` column. On a search cache miss, a requested embedding is fetched before the search service issues its first SQL statement. If the provider fails or returns no embedding, the query applies the full-text predicate instead of hybrid scoring. When `embed_query` returns a vector, a hybrid relevance score is computed as `VECTOR_WEIGHT * vector_score + TEXT_WEIGHT * text_score`.

```mermaid
graph TD
    Client -->|GET /properties| EP[app/api/.../properties.py]
    EP --> SRV[app/services/property/search.py]
    SRV --> Geo[ST_DWithin + ST_Distance]
    SRV --> FTS[__ts_vector__ match]
    SRV --> Vec[pgvector cosine via embed_query]
    Geo & FTS & Vec --> Hybrid[VECTOR_WEIGHT*vec + TEXT_WEIGHT*text]
    Hybrid --> Cursor[keyset on the sort keys, then id]
    Cursor --> Client3[CursorPage: items, next_cursor, has_more, total]
    Client -->|POST /swipes| SW[swipe.py record_swipe]
    SW --> UserSwipe[(UserSwipe table)]
    SW -->|if liked| PropLike[Property.like_count += 1]
    Client -->|POST /visits| VS[visit.py create_visit]
    VS -->|flatmate_meet| CTX[_validate_flatmate_visit_context]
```

Service functions fetch `limit + 1` rows to detect `has_more`, slice back to `limit`, and encode the sort key values of the last kept row, plus its id, into `next_payload`. Every sort (`newest`, `price_low`, `price_high`, `distance`, `popular`, `relevance`) ends with `id`, so rows with equal sort values keep a stable order. Endpoints wrap the result with `build_cursor_page` from `app/schemas/pagination.py`, and pass the same filter dict to `CursorParams.decoded()` and `build_cursor_page()`. `total` is set only when the request sends `include_total=true`.

### Listing cards

Use `GET /api/v1/properties/cards` for server-rendered results and map markers. It accepts the same filters, optional authentication, sort order, cursor and `include_total` as `GET /api/v1/properties`. Clients can use the returned cursor with the full list for later pages if they keep the same filters.

Each `PropertyCard` includes the listing ID, title, type, purpose, prices, bedrooms, bathrooms, area, furnishing, locality, coordinates, distance, main image, gallery photos and `virtual_tour_url`. The same price derivation and floor-plan separation apply. The response excludes owner contacts, full descriptions, floor plans and management data. One batched lookup refreshes the tour URL after cache reads. Cards prefer an external HTTPS URL and otherwise use the eligible public linked tour. Request the full listing for `tour_id` and `tour_cover_pano_url`.

### Locality inventory and landing counts

`GET /api/v1/properties/locality-inventory` returns anonymous `LocalityHome` cursor pages sorted by newest. Each row adds the public full address and creation time to the card so place pages can match building names and order homes. It excludes owner contact information. `GET /api/v1/properties/landing-counts?city=Gurugram` groups visible listings by purpose and property type. Each row gives the all-city total and the city total using the same aliases as the list. Missing groups have zero homes.

Search requests with totals skip the count query when the first page contains the entire result set. An additional row or a cursor still requires the unpaginated count.

### Viewer-dependent fields

`owner_contact` shows the owner's number only to the owner and to admins. A signed-in viewer gets their own relationship manager's `contact_number` (`users.agent_id`, active agents only). Agents get the owner's agent. Guests and viewers with no manager get the company number (`COMPANY_CONTACT_NUMBER`, default `+919999900876`). An agent whose listing owner has no active agent with a number also gets the company number. `agent` on the detail response names the same person as `owner_contact`: the owner's agent for the owner, admins and agents (null for agents when that agent has no number), the viewer's own manager for other signed-in users, and null for guests and users with no manager. `listing_preferences` shows only the public keys to other people. The owner also gets back their own form answers: `electricity_included`, `electricity_est`, `cook_cost`, `maid_cost`, `preferred_age_min`, `preferred_age_max` and `non_negotiables`. On update only the owner and admins can change these seven: from the owner's agent they are ignored. `agent` (PropertyAgent) is returned on the detail response only, because the detail screen reads it. List, search, recommendation and write responses do not carry it.

Anonymous first-page search results are cached per filter set. The service uses the same key for reads and writes. It includes `include_total` and the requested limit. Signed-in searches and later pages bypass this cache. A cached entry keeps the raw `owner_contact` and the agent, and the response is masked for the current viewer at read time.

Swipes are idempotent: `record_swipe` looks up an existing `UserSwipe` row by `(user_id, property_id)` and updates it in place, only incrementing `Property.like_count` on the first like transition. If the property has been deleted, the endpoint silently returns success to avoid client errors. Visits support both `property_tour` and `flatmate_meet` contexts; the latter requires a canonical pair `(user_one_id, user_two_id)` and either an existing `UserConversation` or `UserMatch`.

## Integration points

- **MCP servers**: discovery and visit tools in `app/mcp/chatgpt/discovery_tools.py` and `visit_tools.py`, owner tools in `app/mcp/user/owner.py`, all call the same service functions. The [AI agent](ai-agent.md) guest tools wrap `get_unified_properties_optimized`.
- **Cache**: `PropertyCacheManager` from [core cache](../systems/cache-subsystem.md) caches property detail, anonymous first-page search results (keyed by filters and `include_total`) and anonymous recommendations (24h TTL on `recs:anon:v1:l{limit}`).
- **Flatmates realtime**: visit status changes in flatmate context queue `visit_updated` via the [flatmates realtime publisher](../systems/core-cross-cutting.md).
- **Vector sync**: `property_embeddings` rows are kept in sync by the [vector sync scheduler](../systems/vector-search.md).
- **Auth**: `get_current_user_optional` lets anonymous users browse; `get_current_active_user` is required for swipes, visits, and the `/me` endpoint.

## Entry points for modification

Add a new filter by extending `UnifiedPropertyFilter` in `app/schemas/property.py`, the query parameter in `build_property_filters` (with bounds that match the model), and the predicate in `app/repositories/property_query_builder.py`. New listing endpoints return `CursorPage[T]` and wrap with `build_cursor_page`, and mask viewer-dependent fields through `app/services/visibility.py`. Owner-scoped flows must go through `pm_authz` when they touch PM entities.

## Key source files

| File | Purpose |
|---|---|
| `app/api/api_v1/endpoints/properties.py` | REST endpoints (19.7 KB) |
| `app/api/api_v1/endpoints/swipes.py` | Swipe endpoints (8.3 KB) |
| `app/api/api_v1/endpoints/visits.py` | Visit endpoints (9.3 KB) |
| `app/api/api_v1/endpoints/agents.py` | Agent endpoints (13.3 KB) |
| `app/services/property/search.py` | Anonymous page cache, keyset pagination and hybrid ranking |
| `app/services/property/crud.py` | CRUD + keyset pagination (649 lines) |
| `app/services/property/recommendations.py` | Recommendations + anon cache |
| `app/services/property/keyset.py` | Keyset predicate and cursor key checks |
| `app/services/visibility.py` | Owner contact and listing_preferences masking |
| `app/services/swipe.py` | Swipe service (390 lines) |
| `app/services/visit.py` | Visit service (547 lines) |
| `app/services/agent/` | Agent service package |
| `app/repositories/property_repository.py` | Reusable query builder |
| `app/schemas/pagination.py` | Cursor helpers shared by all paginated endpoints |

## Customer journeys

The staff portal's Customer CRM connects signed-in activity, callback requests, property interest, assignments and follow-ups. Unlinked guest requests stay in the Leads inbox. See [customer operations](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md) for event semantics, access and rollout.

## Staff Operations

The portal reads recent listings, customer accounts and queue counts from the Operations API. Agents see assigned records. A listing follows its owner's agent. The service combines records from marketplace, stays, property management, Flatmates, Tours, Data Hub, support, publishing, Design Studio and AI. See [rollout and scope](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md#staff-operations).

### Sample bug reports

Development and test databases on loopback can receive example tickets tagged `seed`. The loader requires a seed account for cleanup and checks for matching examples with a seed reporter or no reporter, including legacy examples without a tag. See [customer operations](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md) for the host and environment checks.
