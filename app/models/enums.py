"""
Enum definitions for database models
"""

from enum import Enum


class PropertyType(str, Enum):
    house = "house"
    apartment = "apartment"
    builder_floor = "builder_floor"
    room = "room"
    villa = "villa"
    plot = "plot"
    condo = "condo"
    penthouse = "penthouse"
    studio = "studio"
    loft = "loft"
    pg = "pg"
    flatmate = "flatmate"
    office = "office"
    shop = "shop"
    warehouse = "warehouse"


PG_FLATMATE_TYPES = {PropertyType.pg, PropertyType.flatmate}


class PropertyPurpose(str, Enum):
    buy = "buy"
    rent = "rent"
    short_stay = "short_stay"


class PropertyStatus(str, Enum):
    available = "available"
    sold = "sold"
    rented = "rented"
    under_offer = "under_offer"
    maintenance = "maintenance"


class ListingGenderPreference(str, Enum):
    any = "any"
    male = "male"
    female = "female"


class ListingSharingType(str, Enum):
    private_room = "private_room"
    shared_room = "shared_room"
    master_bedroom = "master_bedroom"
    entire_flat = "entire_flat"


class BookingStatus(str, Enum):
    pending = "pending"
    confirmed = "confirmed"
    checked_in = "checked_in"
    checked_out = "checked_out"
    cancelled = "cancelled"
    completed = "completed"


class PaymentStatus(str, Enum):
    pending = "pending"
    partial = "partial"
    paid = "paid"
    refunded = "refunded"
    failed = "failed"


class VisitStatus(str, Enum):
    requested = "requested"
    confirmed = "confirmed"
    completed = "completed"
    cancelled = "cancelled"
    reschedule_suggested = "reschedule_suggested"


class FlatmatesMode(str, Enum):
    room_poster = "room_poster"
    seeker = "seeker"
    co_hunter = "co_hunter"
    open_to_both = "open_to_both"


class FlatmatesProfileStatus(str, Enum):
    draft = "draft"
    pending_review = "pending_review"
    active = "active"
    paused = "paused"
    rejected = "rejected"


class SleepSchedule(str, Enum):
    early_bird = "early_bird"
    flexible = "flexible"
    night_owl = "night_owl"


class Cleanliness(str, Enum):
    minimal = "minimal"
    tidy = "tidy"
    spotless = "spotless"


class FoodHabits(str, Enum):
    vegetarian = "vegetarian"
    vegan = "vegan"
    non_vegetarian = "non_vegetarian"
    eggetarian = "eggetarian"
    no_preference = "no_preference"


class FlatmatesSmokingType(str, Enum):
    never = "never"
    occasionally = "occasionally"
    regularly = "regularly"


class FlatmatesDrinkingType(str, Enum):
    never = "never"
    occasionally = "occasionally"
    regularly = "regularly"


class KitchenType(str, Enum):
    vegetarian = "vegetarian"
    non_vegetarian = "non_vegetarian"
    eggetarian = "eggetarian"
    any = "any"


class VentilationType(str, Enum):
    good = "good"
    average = "average"
    poor = "poor"


class FurnishingLevel(str, Enum):
    """Stored in properties.furnishing_level (VARCHAR); the wire values are these."""

    furnished = "furnished"
    semi_furnished = "semi_furnished"
    unfurnished = "unfurnished"


class MoveInTimeline(str, Enum):
    """Query value for GET /properties move_in. ``flexible`` applies no filter."""

    immediate = "immediate"
    within_1_week = "within_1_week"
    within_2_weeks = "within_2_weeks"
    this_month = "this_month"
    next_month = "next_month"
    within_1_month = "within_1_month"
    within_2_months = "within_2_months"
    within_3_months = "within_3_months"
    flexible = "flexible"


class GuestsPolicy(str, Enum):
    no_overnight_guests = "no_overnight_guests"
    occasional_ok = "occasional_ok"
    open_house = "open_house"


class WorkStyle(str, Enum):
    wfh = "wfh"
    office = "office"
    hybrid = "hybrid"


class SwipeTargetType(str, Enum):
    property = "property"
    user = "user"


class SwipeAction(str, Enum):
    pass_ = "pass"
    like = "like"
    super_like = "super_like"


class VisitContext(str, Enum):
    property_tour = "property_tour"
    flatmate_meet = "flatmate_meet"


class ConversationApp(str, Enum):
    flatmates = "flatmates"
    pm = "pm"
    real_estate = "real_estate"
    stays = "stays"


class ConversationSource(str, Enum):
    listing_interest = "listing_interest"
    profile_match = "profile_match"
    booking_inquiry = "booking_inquiry"
    property_inquiry = "property_inquiry"
    lease_inquiry = "lease_inquiry"
    other = "other"


class ConversationStatus(str, Enum):
    active = "active"
    archived = "archived"
    blocked = "blocked"
    closed = "closed"


class UserMatchStatus(str, Enum):
    active = "active"
    unmatched = "unmatched"
    blocked = "blocked"


class MessageType(str, Enum):
    text = "text"
    image = "image"
    system = "system"
    visit_request = "visit_request"


class UserReportReason(str, Enum):
    spam = "spam"
    fake_profile = "fake_profile"
    abuse = "abuse"
    inappropriate = "inappropriate"
    other = "other"


class UserReportStatus(str, Enum):
    open = "open"
    reviewed = "reviewed"
    dismissed = "dismissed"
    actioned = "actioned"


class AgentType(str, Enum):
    general = "general"
    specialist = "specialist"
    senior = "senior"


class ExperienceLevel(str, Enum):
    beginner = "beginner"
    intermediate = "intermediate"
    expert = "expert"


class BugType(str, Enum):
    ui_bug = "ui_bug"
    functionality_bug = "functionality_bug"
    performance_issue = "performance_issue"
    crash = "crash"
    feature_request = "feature_request"
    other = "other"


class BugSeverity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class BugStatus(str, Enum):
    open = "open"
    in_progress = "in_progress"
    resolved = "resolved"
    closed = "closed"


class PageFormat(str, Enum):
    html = "html"
    markdown = "markdown"
    json = "json"


class ImageCategory(str, Enum):
    room = "room"
    hall = "hall"
    kitchen = "kitchen"
    bathroom = "bathroom"
    balcony = "balcony"
    terrace = "terrace"
    garden = "garden"
    parking = "parking"
    entrance = "entrance"
    exterior = "exterior"
    interior = "interior"
    others = "others"
    floor_plan = "floor_plan"


class UserRole(str, Enum):
    user = "user"
    agent = "agent"
    admin = "admin"


class DevicePlatform(str, Enum):
    """Push-notification device platform. Sent by the mobile and web clients."""

    android = "android"
    ios = "ios"
    web = "web"


class AppKey(str, Enum):
    """Client app identifier used by app versions, version checks and onboarding."""

    ghar = "ghar"
    estate = "estate"
    flatmates = "flatmates"
    stays = "stays"


class AuthMethod(str, Enum):
    """Last authentication method used by a user.

    Mirrors the client-side login state-machine. Stored as a TEXT column with a
    DB-level CHECK constraint (see 20260621000001_core_identity.sql); not a PG enum.
    """

    google = "google"
    apple = "apple"
    email_password = "email_password"
    phone_password = "phone_password"
    phone_otp = "phone_otp"
    email_otp = "email_otp"


# --------------------
# Property Management
# --------------------


class ManagedPropertyStatus(str, Enum):
    draft = "draft"
    active = "active"
    archived = "archived"


class RentalApplicationStatus(str, Enum):
    applicant = "applicant"
    approved = "approved"
    rejected = "rejected"


class ApplicationFieldType(str, Enum):
    """Input type of a custom question on a rental application form."""

    text = "text"
    textarea = "textarea"
    number = "number"
    date = "date"
    boolean = "boolean"
    select = "select"


class TenantStatus(str, Enum):
    """Tenancy state shown on the tenant summary. Computed from the tenant's leases."""

    active = "active"
    vacated = "vacated"


class LeaseStatus(str, Enum):
    draft = "draft"
    pending_signature = "pending_signature"
    active = "active"
    expiring_soon = "expiring_soon"
    expired = "expired"
    terminated = "terminated"
    renewed = "renewed"


class PaymentMethod(str, Enum):
    cash = "cash"
    bank_transfer = "bank_transfer"
    upi = "upi"
    cheque = "cheque"
    online = "online"
    other = "other"


class RentPaymentStatus(str, Enum):
    """pending: a tenant claim that does not change the charge. settled: counts toward the balance."""

    pending = "pending"
    settled = "settled"


class RentChargeStatus(str, Enum):
    pending = "pending"
    partial = "partial"
    paid = "paid"
    overdue = "overdue"
    waived = "waived"


class ExpenseCategory(str, Enum):
    maintenance = "maintenance"
    repairs = "repairs"
    insurance = "insurance"
    property_tax = "property_tax"
    hoa = "hoa"
    utilities = "utilities"
    marketing = "marketing"
    legal = "legal"
    other = "other"


class MaintenanceUrgency(str, Enum):
    emergency = "emergency"
    high = "high"
    medium = "medium"
    low = "low"


# Priority keyword from users and widgets -> stored urgency. "urgent" is the widget label.
PRIORITY_TO_URGENCY: dict[str, MaintenanceUrgency] = {
    "low": MaintenanceUrgency.low,
    "medium": MaintenanceUrgency.medium,
    "high": MaintenanceUrgency.high,
    "urgent": MaintenanceUrgency.emergency,
    "emergency": MaintenanceUrgency.emergency,
}


class MaintenanceCategory(str, Enum):
    plumbing = "plumbing"
    electrical = "electrical"
    hvac = "hvac"
    appliance = "appliance"
    structural = "structural"
    pest_control = "pest_control"
    cleaning = "cleaning"
    other = "other"


class MaintenanceRequestStatus(str, Enum):
    open = "open"
    in_review = "in_review"
    work_order_created = "work_order_created"
    resolved = "resolved"
    closed = "closed"


class WorkOrderStatus(str, Enum):
    created = "created"
    assigned = "assigned"
    in_progress = "in_progress"
    completed = "completed"
    closed = "closed"
    cancelled = "cancelled"


class DocumentType(str, Enum):
    lease_agreement = "lease_agreement"
    id_proof = "id_proof"
    address_proof = "address_proof"
    income_proof = "income_proof"
    inspection_report = "inspection_report"
    receipt = "receipt"
    invoice = "invoice"
    property_deed = "property_deed"
    insurance_policy = "insurance_policy"
    other = "other"


class InspectionType(str, Enum):
    move_in = "move_in"
    move_out = "move_out"
    routine = "routine"


# --------------------
# 360 Virtual Tours
# --------------------


class TourStatus(str, Enum):
    draft = "draft"
    published = "published"
    archived = "archived"


class TourVisibility(str, Enum):
    """Tour visibility controls access permissions.

    - private: Only the owner can view the tour (requires authentication)
    - unlisted: Anyone with the link can view, but not indexed in public listings
    - public: Visible in public listings and searchable
    """

    private = "private"
    unlisted = "unlisted"
    public = "public"


class StorageFolderType(str, Enum):
    """Client folder type for every upload endpoint. Unknown values are a 422.

    Maps to the internal StorageFolder in app/services/storage_paths.py.
    """

    AVATAR = "avatar"
    PROPERTY_IMAGE = "property_image"
    PROPERTY_VIDEO = "property_video"
    PROPERTY_DOCUMENT = "property_document"
    TOUR_THUMBNAIL = "tour_thumbnail"
    TOUR_ORIGINAL = "tour_original"
    SCENE = "scene"
    DOCUMENT_LEASE = "document_lease"
    DOCUMENT_MAINTENANCE = "document_maintenance"
    DOCUMENT_GENERAL = "document_general"
    GENERIC = "generic"


class UploadStatus(str, Enum):
    """Lifecycle of a media row: a direct upload is pending until confirmed."""

    pending = "pending"
    complete = "complete"
    failed = "failed"


class CaptureSessionStatus(str, Enum):
    """Lifecycle of a mobile guided-capture session.

    draft → capturing → review → uploading → processing → ready
    Any non-terminal state may transition to failed or cancelled.
    """

    draft = "draft"
    capturing = "capturing"
    review = "review"
    uploading = "uploading"
    processing = "processing"
    ready = "ready"
    failed = "failed"
    cancelled = "cancelled"


class CaptureTrackingBackend(str, Enum):
    """How device pose was estimated for a capture frame."""

    none = "none"
    imu_pdr = "imu_pdr"
    arkit = "arkit"
    arcore = "arcore"
    # Tours v2 P1 (capture log v1 names). JSON only (frame_metadata), no PG enum.
    coremotion = "coremotion"
    game_rotation_vector = "game_rotation_vector"
    synthetic = "synthetic"


class CaptureMode(str, Enum):
    """How frames were captured at a waypoint."""

    multi_yaw = "multi_yaw"
    equirect = "equirect"
    video_spin = "video_spin"


class HotspotType(str, Enum):
    navigation = "navigation"
    info = "info"
    audio = "audio"
    video = "video"
    link = "link"
    custom = "custom"


class HotspotAutoSource(str, Enum):
    """Who placed a hotspot. The server sets it; clients show geometry and llm as estimated."""

    geometry = "geometry"
    llm = "llm"
    manual = "manual"


class SceneProvenance(str, Enum):
    """Where the pixels of a scene come from (scenes.provenance)."""

    camera_360 = "camera_360"
    phone_stitch = "phone_stitch"
    rendered_from_plan = "rendered_from_plan"
    video_keyframe = "video_keyframe"
    ai_edited = "ai_edited"
    ai_generated = "ai_generated"


class TourSourceMode(str, Enum):
    """How the tour was made (tours.source_mode)."""

    capture = "capture"
    upload = "upload"
    video = "video"
    floor_plan = "floor_plan"
    mixed = "mixed"
    map = "map"


class TourModerationStatus(str, Enum):
    """Moderation state of a tour. flagged and rejected tours are hidden on public paths."""

    none = "none"
    flagged = "flagged"
    approved = "approved"
    rejected = "rejected"


class TourModerationAction(str, Enum):
    """Moderation actions (API only, not stored)."""

    flag = "flag"
    approve = "approve"
    reject = "reject"


class WorldKind(str, Enum):
    """Kind of 3D world attached to a tour (tour_worlds.kind)."""

    splat = "splat"
    mesh = "mesh"
    dollhouse = "dollhouse"
    massing = "massing"
    exterior = "exterior"


class WorldFormat(str, Enum):
    """File format of a tour world (tour_worlds.format)."""

    sog = "sog"
    spz = "spz"
    rad = "rad"
    glb = "glb"


class WorldStatus(str, Enum):
    """Build state of a tour world (tour_worlds.status)."""

    pending = "pending"
    processing = "processing"
    ready = "ready"
    failed = "failed"


class WorldProvenance(str, Enum):
    """Where a tour world comes from (tour_worlds.provenance)."""

    video_capture = "video_capture"
    rendered_from_plan = "rendered_from_plan"
    map_data = "map_data"
    ai_generated = "ai_generated"
    uploaded = "uploaded"


class PlanSource(str, Enum):
    """Input of a metric plan model (plan_models.source)."""

    image = "image"
    roomplan = "roomplan"
    video = "video"
    # Tours v2 P1: a plan estimated from the panoramas of the tour (assembly v2).
    panoramas = "panoramas"


class TourUploadKind(str, Enum):
    """Kinds of presigned tour upload (API only, not stored)."""

    pano_original = "pano_original"
    video = "video"
    capture_log = "capture_log"
    floor_plan = "floor_plan"
    roomplan = "roomplan"
    # Tours v2 P1: one JPEG frame of a capture session (R2 folder frames).
    capture_frame = "capture_frame"


class TourLocationSource(str, Enum):
    """Who wrote a tour location (tour_locations.source).

    capture and exif fill only empty fields; owner always wins.
    """

    capture = "capture"
    exif = "exif"
    owner = "owner"


# --------------------
# Data Hub
# --------------------


class ScraperStatus(str, Enum):
    running = "running"
    success = "success"
    partial = "partial"
    failed = "failed"


class AuctionPropertyType(str, Enum):
    """Normalized property type of a bank or court auction. Ingest maps scraper text to this set."""

    residential = "residential"
    commercial = "commercial"
    industrial = "industrial"
    plot = "plot"


class AuctionKind(str, Enum):
    """Which auction table a row comes from. Bank and court ids are separate sequences."""

    bank = "bank"
    court = "court"


class AuctionSource(str, Enum):
    # Original
    sarfaesi = "sarfaesi"
    ibapi = "ibapi"
    mstc = "mstc"
    drt = "drt"
    ecourts = "ecourts"
    # Central / Quasi-Govt
    ibbi = "ibbi"
    baanknet = "baanknet"
    # Delhi
    dda = "dda"
    dfc_delhi = "dfc_delhi"
    # Gurugram / Haryana
    hsvp = "hsvp"
    hsvp_procure247 = "hsvp_procure247"
    dtcp = "dtcp"
    # Meerut / UP
    mda = "mda"
    yeida = "yeida"
    # Aggregators
    bank_eauctions = "bank_eauctions"
    eauctions_india = "eauctions_india"
    auction_bazaar = "auction_bazaar"
    eauction_dekho = "eauction_dekho"
    findauction = "findauction"
    findauction_prop = "findauction_prop"
    auction_tiger = "auction_tiger"
    # Individual Banks
    sbi = "sbi"
    pnb = "pnb"
    bob = "bob"
    canara = "canara"
    hdfc = "hdfc"
    icici = "icici"
    union = "union"
    yes_bank = "yes_bank"


class GazetteType(str, Enum):
    land_acquisition = "land_acquisition"
    rate_revision = "rate_revision"
    policy = "policy"
    clu_change = "clu_change"


class ComplaintNature(str, Enum):
    delay = "delay"
    quality = "quality"
    refund = "refund"
    compensation = "compensation"
    other = "other"


class ProjectStage(str, Enum):
    """Lifecycle stage of a registered project.

    Only the values a filing date can evidence are produced today. ``launched``
    and ``stalled`` are deliberately absent: neither follows from a filed date,
    so claiming one would be a guess.
    """

    pre_launch = "pre_launch"
    under_construction = "under_construction"
    near_possession = "near_possession"
    completed = "completed"


class ProjectPriceSource(str, Enum):
    """Where a price point came from. Only ``filing`` and ``launch`` are official figures."""

    launch = "launch"
    filing = "filing"
    derived = "derived"


class ProjectPersonRole(str, Enum):
    """Role of a person listed in REP-I.

    Company roles come from Part A; ``licensee`` covers the co-licensees named in
    Part B, who own the land but hold no company office.
    """

    chairman = "chairman"
    managing_director = "managing_director"
    director = "director"
    authorised_representative = "authorised_representative"
    licensee = "licensee"
    other = "other"


class MarketSentiment(str, Enum):
    """Direction of a micro-market over the pulse window.

    ``unknown`` is not a direction: it means no reading could be taken. The
    register publishes no buyer-facing price, so the price move is always absent,
    and the fallback signal (filings inside the window) needs a registration date
    the Delhi register never states. ``neutral`` would claim a flat market on that
    evidence; ``unknown`` says the evidence is missing.
    """

    positive = "positive"
    neutral = "neutral"
    negative = "negative"
    unknown = "unknown"


# --------------------
# Tour AI Jobs
# --------------------


class AIJobStatus(str, Enum):
    pending = "pending"
    processing = "processing"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class AIJobType(str, Enum):
    """Job types the tour AI services write to ai_jobs.job_type."""

    analyze_scene = "analyze_scene"
    analyze_scenes = "analyze_scenes"
    generate_description = "generate_description"
    generate_descriptions = "generate_descriptions"
    generate_tour = "generate_tour"
    optimize_tour = "optimize_tour"
    spatial_connect = "spatial_connect"
    analyze_floor_plan = "analyze_floor_plan"
    suggest_hotspots = "suggest_hotspots"
    suggest_tour_hotspots = "suggest_tour_hotspots"
    panorama_stitch = "panorama_stitch"
    # Tours v2 (WS0). Result models arrive with their handlers.
    pano_derive = "pano_derive"
    tour_media_purge = "tour_media_purge"
    pano_stitch_v3 = "pano_stitch_v3"
    floorplan_build = "floorplan_build"
    floorplan_render = "floorplan_render"
    video_to_tour = "video_to_tour"
    video_to_world = "video_to_world"
    depth = "depth"
    blur = "blur"
    inpaint = "inpaint"
    # Tours v2 (P1): level, privacy blur, nadir patch and depth, then derive.
    pano_preprocess = "pano_preprocess"
    floorplan_parse = "floorplan_parse"
    building_massing = "building_massing"
    atlas_draft = "atlas_draft"
    stage_room = "stage_room"


class AIJobQueue(str, Enum):
    """Worker queue of an ai_jobs row (ai_jobs.queue)."""

    cpu = "cpu"
    gpu = "gpu"


class TourTier(str, Enum):
    """Tour credit tier (tour_entitlements.tier)."""

    free = "free"
    agent = "agent"
    builder = "builder"
    team = "team"


class CreditLedgerReason(str, Enum):
    """Reason of an ai_credit_ledger row."""

    monthly_grant = "monthly_grant"
    reserve = "reserve"
    refund = "refund"
    adjust = "adjust"


class TourEventType(str, Enum):
    """Analytics event types. Viewers post the first group; like and unlike are written by the like routes."""

    view = "view"
    scene_view = "scene_view"
    hotspot_click = "hotspot_click"
    share = "share"
    fullscreen_enter = "fullscreen_enter"
    fullscreen_exit = "fullscreen_exit"
    vr_enter = "vr_enter"
    vr_exit = "vr_exit"
    session_start = "session_start"
    session_end = "session_end"
    session_duration = "session_duration"
    like = "like"
    unlike = "unlike"


class CustomDomainVerificationStatus(str, Enum):
    pending = "pending"
    verified = "verified"
    failed = "failed"


class CustomDomainSSLStatus(str, Enum):
    none = "none"
    pending = "pending"
    active = "active"
    failed = "failed"


class AgentInteractionType(str, Enum):
    chat = "chat"
    call = "call"
    email = "email"


# --------------------
# Flatmates Moderation
# --------------------


class ListingModerationStatus(str, Enum):
    """Status values stored in listing_preferences JSON for flatmate listings."""

    pending_review = "pending_review"
    live = "live"
    paused = "paused"
    rejected = "rejected"


class ModerationAction(str, Enum):
    """Actions available when moderating a flatmate listing."""

    approve = "approve"
    reject = "reject"
    request_edit = "request_edit"


class ReportAction(str, Enum):
    """Actions available when moderating a user report."""

    dismiss = "dismiss"
    warn_user = "warn_user"
    suspend_user = "suspend_user"
    escalate = "escalate"


# --------------------
# Blog
# --------------------


class BlogPostStatus(str, Enum):
    """Lifecycle status for a blog post.

    - draft: not visible publicly (work in progress)
    - published: visible publicly
    - archived: hidden from public listings but retained
    - scheduled: will be auto-published at ``scheduled_at``
    """

    draft = "draft"
    published = "published"
    archived = "archived"
    scheduled = "scheduled"
