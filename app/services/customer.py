from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import (
    BadRequestException,
    ExternalServiceError,
    ForbiddenException,
    NotFoundException,
)
from app.schemas.customer import CustomerAction, Touch
from app.services.auth import revoke_all_user_sessions
from app.services.auth_user_cache import invalidate_auth_user
from app.services.notification_config import NOTIFICATION_TYPES
from app.services.notification_dispatcher import dispatch_notification_to_users
from app.utils.geo import escape_like_pattern

WORKFLOW = {"Note", "Task", "Complete", "Tag", "Untag", "Stage", "Intent"}
SALES = WORKFLOW | {"Assign", "Balance", "Notify", "Brief"}
PERMISSIONS = {
    "reader": set(),
    "analyst": {"Export"},
    "support": WORKFLOW,
    "sales": SALES,
    "operations": SALES | {"Revoke", "Suspend", "Reactivate"},
    "super": SALES | {"Revoke", "Suspend", "Reactivate", "Export"},
}


def access(actor: int) -> dict:
    role = settings.CRM_ROLES.get(actor, "reader" if settings.CRM_ROLES else "super")
    return {"role": role, "actions": sorted(PERMISSIONS[role])}


def require_permission(actor: int, kind: str):
    if kind not in access(actor)["actions"]:
        raise ForbiddenException(detail="Your CRM role does not allow this action")


async def callback_workflow(db, uid, lead_id):
    """Optionally schedule a task and assign an available agent on a signed-in callback."""
    target = await rows(
        db,
        "select agent_id,supabase_user_id from users where id=:uid and role='user' for update",
        uid=uid,
    )
    if not target:
        return None
    reason = f"Callback #{lead_id}"
    if settings.CRM_CALLBACK_HOURS:
        await db.execute(
            text("""insert into customer_actions(user_id,kind,value,reason,due)
            values(:uid,'Task','Respond to callback',:reason,now()+make_interval(hours=>:hours))"""),
            {"uid": uid, "reason": reason, "hours": settings.CRM_CALLBACK_HOURS},
        )
    if settings.CRM_BALANCE_CALLBACKS and target[0]["agent_id"] is None:
        agents = await rows(
            db,
            """select id from agents a where is_active and is_available
        order by (select count(*) from users where agent_id=a.id),id limit 1 for update skip locked""",
        )
        if agents:
            aid = agents[0]["id"]
            await db.execute(
                text("update users set agent_id=:aid where id=:uid"), {"aid": aid, "uid": uid}
            )
            await db.execute(
                text(
                    "update agents set total_users_assigned=coalesce(total_users_assigned,0)+1 where id=:aid"
                ),
                {"aid": aid},
            )
            await db.execute(
                text("""insert into customer_actions(user_id,kind,value,reason)
                values(:uid,'Balance',:value,:reason)"""),
                {"uid": uid, "value": f"Agent #{aid}", "reason": reason},
            )
            return target[0]["supabase_user_id"]
    return None


async def rows(db: AsyncSession, sql: str, **params) -> list[dict]:
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings()]


async def track(db, uid, event: Touch):
    if not settings.CRM_EVENTS_ENABLED:
        return
    # Serialize duplicate submissions even across tabs and API workers.
    await db.execute(text("select pg_advisory_xact_lock(:uid)"), {"uid": uid})
    await db.execute(
        text("""
    insert into customer_events(user_id,product,platform,kind,property_id,intent,source,medium,campaign,content,term,referral,landing)
    select :uid,:product,:platform,:kind,:property_id,:intent,:source,:medium,:campaign,:content,:term,:referral,:landing
    where (cast(:property_id as bigint) is null or exists(select from properties where id=:property_id))
      and (select count(*) from customer_events where user_id=:uid and created_at>now()-interval '1 hour')<120
      and not exists (select from customer_events where user_id=:uid and product=:product and platform=:platform and kind=:kind
        and property_id is not distinct from :property_id and intent is not distinct from :intent
        and source is not distinct from :source and campaign is not distinct from :campaign
        and created_at>now()-case when :kind='Session' then interval '30 minutes' else interval '1 minute' end)
    """),
        dict(uid=uid, **event.model_dump()),
    )
    await db.commit()


QUEUES = {
    "Priority": "score>=20 and agent_id is null and stage not in ('Lost','Converted')",
    "Uncontacted": "callbacks>0 and stage in ('New','Assigned') and not exists(select from agent_interactions i where i.user_id=d.id)",
    "Overdue": "due<now()",
    "Tasks": "due is not null",
    "Unassigned": "agent_id is null",
    "Inactive": "last_active<now()-interval '30 days'",
    "No results": "exists(select from user_search_history s where s.user_id=d.id and s.results_count=0 and s.created_at>now()-interval '7 days')",
    "Upcoming": "exists(select from visits v where v.user_id=d.id and v.status in ('requested','confirmed') and v.scheduled_date between now() and now()+interval '7 days')",
    "Missed": "exists(select from visits v where v.user_id=d.id and v.status='confirmed' and v.scheduled_date<now())",
    "Failed payments": "exists(select from bookings b where b.user_id=d.id and b.payment_status='failed')",
}


async def directory(db, q, queue, stage, sort, offset, **filters) -> list[dict]:
    clauses = ["true"]
    args = {"offset": offset}
    if queue:
        if queue not in QUEUES:
            raise BadRequestException(detail="Unknown queue")
        clauses.append(QUEUES[queue])
    if stage:
        clauses.append("stage=:stage")
        args["stage"] = stage
    if q:
        clauses.append(
            "(concat_ws(' ',full_name,source,campaign,city,intent,agent,labels,platform) ilike :q or id::text=:id)"
        )
        args.update(q=f"%{escape_like_pattern(q)}%", id=q)
    for key in ("source", "intent", "platform", "city", "agent", "campaign"):
        if filters.get(key):
            clauses.append(f"{key} ilike :{key}")
            args[key] = escape_like_pattern(filters[key])
    if filters.get("verified") is not None:
        clauses.append("phone_verified=:verified")
        args["verified"] = filters["verified"]
    for key, column in (("active", "is_active"), ("onboarded", "onboarded")):
        if filters.get(key) is not None:
            clauses.append(f"{column}=:{key}")
            args[key] = filters[key]
    if filters.get("joined_days"):
        clauses.append("created_at>=now()-make_interval(days=>:joined_days)")
        args["joined_days"] = filters["joined_days"]
    if filters.get("budget") is not None:
        clauses.append(
            """case when budget_max ~ '^[0-9]+([.][0-9]+)?$' then cast(budget_max as numeric)<=:budget else false end"""
        )
        args["budget"] = filters["budget"]
    order = {
        "score": "score desc",
        "active": "last_active desc",
        "due": "due nulls last",
        "new": "created_at desc",
    }.get(sort, "score desc")
    return await rows(
        db,
        f"""select d.*,count(*) over() matches from customer_directory d where {" and ".join(clauses)}
    order by {order},id desc limit 50 offset :offset""",
        **args,
    )


async def timeline(db, uid, product, kind, days, offset) -> list[dict]:
    return await rows(
        db,
        """select e.*,u.full_name,p.title from customer_activity e join users u on u.id=e.user_id and u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__')
      left join properties p on p.id=e.property_id
      where (cast(:uid as bigint) is null or e.user_id=:uid) and (:kind='' or e.kind=:kind)
      and (:product='' or e.product=:product) and (:days=0 or e.created_at>=now()-make_interval(days=>:days))
      order by e.created_at desc,e.user_id,e.kind,e.ref desc limit 50 offset :offset""",
        uid=uid,
        kind=kind,
        product=product,
        days=days,
        offset=offset,
    )


async def profile(db, uid) -> dict:
    people = await rows(
        db,
        """select d.*,u.email_verified,u.last_auth_method,u.last_auth_method_at,
      u.estate_onboarding_completed,u.flatmates_onboarding_completed,u.stays_onboarding_completed,
      u.preferences->'property_type' types,u.preferences->'location_preference' locations,
      u.preferences->>'bedrooms_min' bedrooms,u.flatmates_move_in_timeline moving,
      u.flatmates_budget_min,u.flatmates_budget_max from customer_directory d join users u on u.id=d.id where d.id=:uid""",
        uid=uid,
    )
    if not people:
        raise NotFoundException(detail="No customer record")
    touches = await rows(
        db,
        """(select * from customer_events where user_id=:uid and source is not null order by created_at,id limit 1)
    union (select * from customer_events where user_id=:uid and source is not null order by created_at desc,id desc limit 1)""",
        uid=uid,
    )
    actions = await audit(db, uid, 0)
    tasks = await rows(
        db,
        """select id,value,due from customer_actions t where user_id=:uid and kind='Task'
    and not exists(select from customer_actions where task_id=t.id) order by due""",
        uid=uid,
    )
    picks = await rows(
        db,
        """select p.id,p.title,p.city,count(*) interactions,max(e.created_at) recent
    from customer_activity e join properties p on p.id=e.property_id where e.user_id=:uid
    and e.kind in ('View','Liked','Callback','Visit') and p.status='available'
    and not exists(select from user_swipes s where s.user_id=:uid and s.property_id=p.id and not s.is_liked)
    group by p.id order by interactions desc,recent desc limit 5""",
        uid=uid,
    )
    # A historical reference rate, only for a sufficiently large mature cohort.
    benchmark = await rows(
        db,
        """with reference_group as (select id,created_at from customer_directory
       where id<>:uid and intent=:intent and intent!='Unknown'
       and created_at between now()-interval '365 days' and now()-interval '30 days')
       select count(*) as sample,round(100.0*count(*) filter(where exists(select from visits v
       where v.user_id=s.id and v.created_at between s.created_at and s.created_at+interval '30 days'))/count(*),1) rate
       from reference_group s having count(*)>=30""",
        uid=uid,
        intent=people[0]["intent"],
    )
    return {
        "benchmark": benchmark[0] if benchmark else None,
        "person": people[0],
        "touches": touches,
        "actions": actions,
        "tasks": tasks,
        "picks": picks,
    }


async def audit(db, uid, offset) -> list[dict]:
    return await rows(
        db,
        """select a.*,u.full_name operator from customer_actions a left join users u on u.id=a.actor
      where (cast(:uid as bigint) is null or user_id=:uid) order by a.id desc limit 50 offset :offset""",
        uid=uid,
        offset=offset,
    )


async def promotion_slots(db, ids: list[int]) -> list[int]:
    """Reserve against the same user locks held through the Notify audit insert."""
    if not ids:
        return []
    cap = NOTIFICATION_TYPES["promotion_generic"].frequency_cap
    if not cap:
        return ids
    await db.execute(
        text("select id from users where id=any(:ids) order by id for update"), {"ids": ids}
    )
    available = await rows(
        db,
        """select u.id from users u left join customer_actions a on
        a.user_id=u.id and a.kind='Notify' and a.created_at>now()-interval '7 days'
        where u.id=any(:ids) and u.is_active group by u.id
        having count(a.id) < :weekly and count(a.id) filter(where a.created_at>now()-interval '24 hours') < :daily""",
        ids=ids,
        weekly=cap.per_week or 2147483647,
        daily=cap.per_day or 2147483647,
    )
    return [r["id"] for r in available]


async def act(db, actor, action: CustomerAction) -> dict:
    require_permission(actor, action.kind)
    targets = await rows(
        db,
        "select id,supabase_user_id,is_active,agent_id from users where role='user' and not is_seed_data and not starts_with(supabase_user_id,'__') and id=any(:ids) order by id for update",
        ids=action.ids,
    )
    if len(targets) != len(action.ids):
        raise NotFoundException(detail="Invalid customer selection")
    kind = action.kind
    if kind == "Notify" and len(await promotion_slots(db, action.ids)) != len(action.ids):
        raise BadRequestException(detail="Recipient inactive or promotion limit reached")
    audit_entries = []
    for target in targets:
        uid = target["id"]
        value = action.value
        task = None
        if kind == "Complete":
            task = int(value)
            tasks = await rows(
                db,
                """select value from customer_actions t where user_id=:uid and id=:task and kind='Task'
              and not exists(select from customer_actions where task_id=t.id)""",
                uid=uid,
                task=task,
            )
            if not tasks:
                raise BadRequestException(detail="Task not open")
            value = tasks[0]["value"]
        if kind in ("Assign", "Balance"):
            if kind == "Balance" and target["agent_id"] is not None:
                raise BadRequestException(detail="Balance only unassigned users")
            agents = await rows(
                db,
                """select id,name from agents a where is_active and is_available and (:aid=0 or id=:aid)
            order by (select count(*) from users where agent_id=a.id),id limit 1 for update""",
                aid=int(value) if kind == "Assign" else 0,
            )
            if not agents:
                raise BadRequestException(detail="No available agent")
            aid = agents[0]["id"]
            if aid != target["agent_id"]:
                await db.execute(
                    text("update users set agent_id=:aid where id=:uid"), {"aid": aid, "uid": uid}
                )
                await db.execute(
                    text(
                        "update agents set total_users_assigned=coalesce(total_users_assigned,0)+1 where id=:aid"
                    ),
                    {"aid": aid},
                )
            value = f"{target['agent_id'] or 'Unassigned'} → {agents[0]['name']} #{aid}"
        if kind in ("Suspend", "Reactivate"):
            await db.execute(
                text("update users set is_active=:active where id=:uid"),
                {"active": kind == "Reactivate", "uid": uid},
            )
            value = kind
        if kind == "Revoke":
            value = "Global refresh token revocation requested"
        if kind == "Notify" and not target["is_active"]:
            raise BadRequestException(detail="Inactive recipient")
        audit_entries.append(
            {
                "uid": uid,
                "actor": actor,
                "kind": kind,
                "value": value,
                "reason": action.reason,
                "due": action.due,
                "task": task,
            },
        )
    await db.execute(
        text("""insert into customer_actions(user_id,actor,kind,value,reason,due,task_id)
        values(:uid,:actor,:kind,:value,:reason,:due,:task)"""),
        audit_entries,
    )
    await db.commit()
    if kind in ("Assign", "Balance", "Suspend", "Reactivate"):
        for target in targets:
            await invalidate_auth_user(str(target["supabase_user_id"]))
    if kind == "Revoke":
        await revoke_all_user_sessions(str(targets[0]["supabase_user_id"]))
    if kind == "Notify":
        result = await dispatch_notification_to_users(
            db,
            user_db_ids=action.ids,
            type_key="promotion_generic",
            title="360Ghar",
            body=action.value,
        )
        return {"processed": result["succeeded"]}
    return {"processed": len(targets)}


async def overview(db, days) -> dict:
    counts = ", ".join(
        f'count(*) filter(where {condition}) as "{name}"' for name, condition in QUEUES.items()
    )
    queues = (await rows(db, f"select {counts} from customer_directory d"))[0]
    trend = await rows(
        db,
        """with periods as (select n,now()-make_interval(days=>:days*n) finish,
    now()-make_interval(days=>:days*(n+1)) start_at from generate_series(0,1) n)
    select n,count(distinct user_id) active,count(*) filter(where kind='Signup') signups,
    count(*) filter(where kind='Callback') callbacks,count(*) filter(where kind='Visit') visits,
    count(*) filter(where kind='Booking') bookings,count(*) filter(where kind='Search') searches,
    count(distinct user_id) filter(where u.created_at<start_at) returning_users
    from periods left join (customer_activity e join users u on u.id=e.user_id and u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__'))
    on e.created_at>=start_at and e.created_at<finish and product!='CRM' group by n order by n""",
        days=days,
    )
    series = await rows(
        db,
        """with events as (
      select floor(extract(epoch from (now()-e.created_at))*14/(:days*86400)) bucket, e.user_id,e.kind
      from customer_activity e join users u on e.user_id=u.id and u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__')
      where e.created_at>now()-make_interval(days=>:days) and e.product!='CRM'
    )
    select now()-make_interval(days=>:days)*(n+1)/14 start_at,count(distinct user_id) customers,
    count(*) filter(where kind='Signup') signups
    from generate_series(0,13) n left join events on bucket=n group by n order by n desc""",
        days=days,
    )
    open_reports = (await rows(db, "select count(*) n from user_reports where status='open'"))[0][
        "n"
    ]
    return {"queues": queues, "trend": trend, "series": series, "open_reports": open_reports}


async def report(db, days) -> dict:
    async def query(sql):
        return await rows(db, sql, days=days)

    # Expand the dimensions after gathering customer metrics once.
    dimensions = ("Acquisition", "Campaigns", "Intent", "Agent workload", "Pipeline")
    reports: dict[str, list[dict]] = {label: [] for label in dimensions}
    grouped = await query("""
      with groups as (
        select dimension,coalesce(value,'Unknown') label,count(*) customers,
          count(*) filter(where callbacks>0) enquired,count(*) filter(where visits>0) visited,
          count(*) filter(where stage='Converted') converted
        from customer_directory
        cross join lateral (values ('Acquisition',source),('Campaigns',campaign),
          ('Intent',intent),('Agent workload',agent),('Pipeline',stage)) g(dimension,value)
        where created_at>=now()-make_interval(days=>:days) group by 1,2
      )
      select * from (select *,row_number() over(partition by dimension order by customers desc,label) rank_num
        from groups) ranked where rank_num<=50 order by dimension,rank_num
    """)
    for row in grouped:
        row.pop("rank_num")
        reports[row.pop("dimension")].append(row)
    reports["Signup forecast"] = await query("""
      with weekly as (
        select n, count(u.id) signups from generate_series(0,7) n
        left join users u on u.created_at>=now()-make_interval(days=>7*(n+1))
          and u.created_at<now()-make_interval(days=>7*n)
          and u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__')
        group by n
      ), estimates as (
        select n,signups,avg(signups) over(order by n rows between 1 following and 4 following) prediction
        from weekly
      )
      select 'Next 7 days' horizon,round(avg(signups) filter(where n<4)) expected_signups,
        round(avg(abs(signups-prediction)) filter(where n<4),1) mean_absolute_error
      from estimates having sum(signups)>=40 and count(*) filter(where signups>0)>=6
        and exists(select from users where role='user' and not is_seed_data and created_at<now()-interval '56 days')
    """)
    reports[
        "Signup funnel"
    ] = await query("""with cohort as (select id from users where role='user' and not is_seed_data and not starts_with(supabase_user_id,'__') and created_at>=now()-make_interval(days=>:days)),
    enquiries as (select user_id,min(created_at) enquiry from leads group by user_id),
    steps as (select id,enquiry from cohort left join enquiries on user_id=id),
    visits_step as (select *, (select min(created_at) from visits where user_id=s.id and created_at>=s.enquiry) visit from steps s)
    select count(*) signups,count(enquiry) enquired,count(visit) visited,count(*) filter(where exists(select from customer_actions a where a.user_id=v.id and a.kind='Stage' and a.value='Converted' and a.created_at>=v.visit)) converted from visits_step v""")
    for period, unit, span in (
        ("Daily", "day", 1),
        ("Weekly", "week", 7),
        ("Monthly", "month", 30),
    ):
        reports[period + " retention"] = await query(f"""
          with cohort as (
            select u.id,u.created_at,date_trunc('{unit}',u.created_at at time zone 'Asia/Kolkata') joined
            from users u where u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__')
              and u.created_at between now()-make_interval(days=>:days) and now()-interval '{2 * span} days'
          ), retained as (
            select distinct c.id from cohort c join customer_activity e on e.user_id=c.id and e.product!='CRM'
              and e.created_at>=c.created_at+interval '{span} days'
              and e.created_at<c.created_at+interval '{2 * span} days'
          )
          select to_char(joined,'DD Mon YYYY') cohort,count(*) eligible,
            count(r.id) returned,round(100.0*count(r.id)/count(*),1) percent
          from cohort c left join retained r on r.id=c.id group by joined order by joined desc
        """)
    reports["Stale listings"] = await query("""
        select p.id,p.title,p.city,p.created_at::date listed from properties p
        where p.status='available' and not p.is_seed_data and p.created_at<now()-make_interval(days=>:days)
        and not exists(select from customer_activity a where a.property_id=p.id and a.kind in ('View','Liked','Callback','Visit')
            and a.created_at>=now()-make_interval(days=>:days))
        order by p.created_at,p.id limit 50""")
    reports[
        "Local demand"
    ] = await query("""select s.*, (select count(*) from properties where lower(city)=s.location and status='available') city_listings from (select lower(search_location) location,count(*) searches,count(*) filter(where results_count=0) empty
    from user_search_history s where search_location is not null and created_at>=now()-make_interval(days=>:days)
    group by lower(search_location) order by 3 desc,2 desc limit 50) s order by 3 desc,2 desc""")
    reports[
        "Product usage"
    ] = await query("""select product,kind,count(*) events,count(distinct e.user_id) users from customer_activity e
    join users u on u.id=e.user_id where u.role='user' and not u.is_seed_data
    and not starts_with(u.supabase_user_id,'__') and e.created_at>=now()-make_interval(days=>:days) group by 1,2 order by 3 desc""")
    reports[
        "Bookings · INR"
    ] = await query("""select payment_status::text payment,count(*) bookings,sum(total_amount) gross,sum(coalesce(refund_amount,0)) refunds from bookings
    where created_at>=now()-make_interval(days=>:days) group by 1""")
    reports["Daily activity"] = await query(
        """select to_char(e.created_at at time zone 'Asia/Kolkata','YYYY-MM-DD') as day,count(distinct user_id) customers,count(*) events from customer_activity e join users u on u.id=e.user_id where u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__') and product!='CRM' and e.created_at>=now()-make_interval(days=>:days) group by 1 order by 1 desc"""
    )
    reports["Response times"] = await query("""with callbacks as (
      select l.user_id,l.created_at, (select min(i.created_at) from agent_interactions i
        where i.user_id=l.user_id and i.created_at>=l.created_at) responded
      from leads l where l.created_at>=now()-make_interval(days=>:days) and l.user_id is not null)
      select coalesce(a.name,'Unassigned') agent,count(*) requests,count(responded) contacted,
      round(avg(extract(epoch from (responded-c.created_at))/3600),1) average_hours
      from callbacks c join users u on u.id=c.user_id left join agents a on a.id=u.agent_id group by 1 order by 2 desc""")
    reports[
        "Inventory gaps"
    ] = await query("""select p.id,p.title,count(*) views,count(distinct e.user_id) visitors
      from customer_events e join properties p on e.property_id=p.id
      where e.kind='View' and p.status='available' and e.created_at>=now()-make_interval(days=>:days)
      and not exists(select from leads l where l.property_id=p.id and l.created_at>=now()-make_interval(days=>:days))
      group by p.id order by 3 desc limit 50""")
    return reports


async def brief(db, uid) -> dict:

    data = (await profile(db, uid))["person"]
    facts = {
        k: data[k]
        for k in (
            "visits",
            "likes",
            "searches",
            "callbacks",
            "bookings",
            "score",
            "onboarded",
            "stage",
        )
    }
    if not settings.AGNES_AI_API_KEY:
        raise BadRequestException(detail="AI summaries are not configured")
    from app.services.ai_agent.agent_service import _agnes_client

    result = (
        await _agnes_client()
        .with_options(max_retries=0, timeout=15)
        .chat.completions.create(
            model=settings.AGNES_TEXT_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": f"Write two concise sentences for a real estate operator. Summarize only these activity counts and CRM stage, then suggest one next step. Never infer identity or financial situation. {facts}",
                }
            ],
        )
    )
    content = result.choices[0].message.content if result.choices else None
    if not isinstance(content, str) or not content.strip():
        raise ExternalServiceError(detail="AI provider returned no summary")
    return {"summary": content.strip()}
