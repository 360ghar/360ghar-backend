"""Read projections returned by the CRM and section-specific operations SQL queries."""

from __future__ import annotations

from typing import Literal

from typing_extensions import NotRequired, TypedDict

from app.schemas.operations import Capability


class CustomerPerson(TypedDict):
    id: int
    full_name: str | None
    created_at: str
    last_active: str
    is_active: bool
    agent: str | None
    source: str
    platform: str | None
    campaign: str | None
    intent: str
    agent_id: int | None
    labels: str | None
    stage: str
    stage_at: str | None
    score: int
    city: str | None
    due: str | None
    next_task: str | None
    budget_min: str | None
    budget_max: str | None
    phone_verified: bool
    email_verified: NotRequired[bool]
    last_auth_method: NotRequired[str | None]
    last_auth_method_at: NotRequired[str | None]
    onboarded: bool
    searches: int
    views: int
    likes: int
    callbacks: int
    visits: int
    bookings: int
    onboarding_points: int
    callback_points: int
    visit_points: int
    like_points: int
    inactivity_points: int
    locations: NotRequired[list[str] | str | None]
    types: NotRequired[list[str] | str | None]
    bedrooms: NotRequired[str | None]
    moving: NotRequired[str | None]
    flatmates_budget_min: NotRequired[float | None]
    flatmates_budget_max: NotRequired[float | None]
    estate_onboarding_completed: NotRequired[bool]
    flatmates_onboarding_completed: NotRequired[bool]
    stays_onboarding_completed: NotRequired[bool]


class DirectoryCustomer(CustomerPerson):
    matches: int


class CustomerActivity(TypedDict):
    created_at: str
    user_id: int
    full_name: str | None
    product: str
    kind: str
    detail: str | None
    property_id: int | None
    title: str | None
    ref: str


class CustomerTask(TypedDict):
    id: int
    value: str
    due: str | None


class CustomerChange(CustomerTask):
    created_at: str
    user_id: int
    operator: str | None
    actor: int | None
    kind: str
    reason: str


class CustomerBenchmark(TypedDict):
    sample: int
    rate: float


class CustomerPick(TypedDict):
    id: int
    title: str
    interactions: int


class CustomerProfile(TypedDict):
    benchmark: CustomerBenchmark | None
    person: CustomerPerson
    tasks: list[CustomerTask]
    actions: list[CustomerChange]
    touches: list[dict[str, str | int | None]]
    picks: list[CustomerPick]


class OperationsRow(TypedDict, total=False):
    """Columns depend on the requested section. Missing keys are not returned."""

    id: int
    title: str | None
    full_name: str | None
    created_at: str | None
    updated_at: str | None
    city: str | None
    image: str | None
    agent: str | None
    source: str | None
    intent: str | None
    stage: str | None
    score: int | None
    platform: str | None
    campaign: str | None
    last_active: str | None
    first_recorded_login: str | None
    last_auth_method_at: str | None
    last_auth_method: str | None
    onboarded: bool | None
    email_verified: bool | None
    phone_verified: bool | None
    budget_min: str | int | None
    budget_max: str | int | None
    searches: int | None
    callbacks: int | None
    next_task: str | None
    owner: str | None
    owner_id: int | None
    locality: str | None
    base_price: float | None
    purpose: str | None
    type: str | None
    status: str | None
    has_tour: bool | None
    possible_duplicate: bool | None
    views: int | None
    likes: int | None
    visits: int | None
    bookings: int | None
    enquiries: int | None
    bedrooms: int | None
    interests: int | None
    latitude: float | None
    longitude: float | None
    created_by: int | None
    approved_by: int | None
    claimed_at: str | None
    area_sqft: float | None
    is_managed: bool | None
    kind: str | None
    product: str | None
    ref: str | int | None
    label: str | None
    priority: str | None
    due: str | None
    deadline: str | None
    attention: bool | None
    customer_id: int | None
    property_id: int | None
    agent_id: int | None
    category: str | None
    action: str | None
    actor: int | None
    detail: str | None
    work_id: int | None
    total: int | None
    latest: str | None
    first_at: str | None
    last_at: str | None
    days: int | None
    mean_price: float | None
    properties: int | None
    name: str | None
    is_available: bool | None
    is_active: bool | None
    role: str | None
    modules: list[Capability]
    capacity: int | None
    territory: str | None
    monthly_target: int | None
    commission_bps: int | None
    completed: int | None
    customers: int | None
    contacts: int | None
    overdue: int | None
    converted: int | None
    rating: float | None
    lat: float | None
    lng: float | None
    listings: int | None
    available: int | None
    average_price: float | None
    booking_reference: str | None
    total_amount: float | None
    refund_amount: float | None
    payment_status: str | None
    body: str | None
    audience: str | None
    requested: int | None
    processed: int | None
    records: int | None
    pending: int | None


class OperationsAccess(TypedDict):
    role: Literal["super_admin", "admin", "agent"]
    agent: int | None
    modules: list[str]


class OperationsRules(TypedDict):
    sla_hours: int
    priority_score: int
    inactivity_days: int


class OperationsBase(TypedDict):
    access: OperationsAccess
    at: str


class OperationsRead(OperationsBase, total=False):
    crm: list[str]
    items: list[OperationsRow]
    more: bool
    products: list[str]
    agents: list[OperationsRow]
    rules: OperationsRules
    modules: list[str]
    super_ids: list[int]
    enabled: bool
    size: int
    totals: dict[str, float]
    work: OperationsRow
    listing: OperationsRow
    person: OperationsRow
    matches: list[OperationsRow]
    history: list[OperationsRow]
    milestones: list[OperationsRow]
    interests: list[OperationsRow]
    peers: int
    median: float | None


class OperationsResult(TypedDict):
    id: int | None
    items: NotRequired[list[OperationsRow]]
    summary: NotRequired[str]


class CustomerAccess(TypedDict):
    role: str
    actions: list[str]


class CustomerBucket(TypedDict):
    start_at: str
    customers: int
    signups: int


class CustomerOverview(TypedDict):
    queues: dict[str, int]
    trend: list[dict[str, int]]
    series: list[CustomerBucket]
    open_reports: int


class CustomerSummary(TypedDict):
    summary: str


class CustomerActionResult(TypedDict):
    processed: int
