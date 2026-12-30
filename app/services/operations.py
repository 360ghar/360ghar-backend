"""Staff operations. All user-selectable filters are values, never SQL fragments."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.core.logging import get_logger
from app.models.enums import UserRole
from app.models.users import User
from app.schemas.operations import Capability, Operation
from app.services.customer import access as crm_access
from app.services.customer import promotion_slots, rows
from app.services.notification_dispatcher import dispatch_notification_to_users
from app.utils.geo import escape_like_pattern

logger = get_logger(__name__)
MODULES = list(get_args(Capability))
CORE = ["Ghar", "Customers", "Visits", "Team", "Inbox", "Stays", "Management"]
PRODUCTS = [
    "Flatmates",
    "Tours",
    "Data Hub",
    "AI",
    "Content",
    "Support",
    "Design Studio",
    "History",
]


def check(ok, message="This operation is outside your access"):
    if not ok:
        raise ForbiddenException(detail=message)


def validate(ok, message):
    if not ok:
        raise BadRequestException(detail=message)


async def scope(db: AsyncSession, user: User) -> dict:
    check(user.role in (UserRole.admin, UserRole.agent))
    if user.role == UserRole.agent:
        check(
            user.agent_id
            and await rows(db, "select id from agents where id=:id and is_active", id=user.agent_id)
        )
        return {"role": "agent", "agent": user.agent_id, "modules": []}
    if user.id in settings.OPS_SUPER_ADMIN_IDS:
        return {"role": "super_admin", "agent": None, "modules": MODULES}
    record = await rows(db, "select modules from ops_staff where user_id=:uid", uid=user.id)
    return {
        "role": "admin",
        "agent": None,
        "modules": record[0]["modules"] if record else ["products", "team", "review"],
    }


def where(f, columns, clock):
    clauses = ["true"]
    for key, expression in columns.items():
        if f.get(key) not in (None, ""):
            clauses.append(
                f"{expression} ilike '%'||:q||'%'" if key == "q" else f"{expression}=:{key}"
            )
    if f.get("start"):
        clauses.append(f"{clock}>=cast(:start as date)::timestamp at time zone 'Asia/Kolkata'")
    if f.get("end"):
        clauses.append(f"{clock}<(cast(:end as date)+1)::timestamp at time zone 'Asia/Kolkata'")
    return " and ".join(clauses)


INVENTORY = {
    "Added in 24h": "p.created_at>now()-interval '24 hours'",
    "Updated": "p.updated_at>p.created_at",
    "No photos": "p.image is null",
    "No tour": "not p.has_tour",
    "Incomplete": "p.image is null or p.city is null or p.area_sqft is null or p.base_price<=0",
    "Duplicates": "p.possible_duplicate",
    "No engagement": "coalesce(p.views,0)+coalesce(p.likes,0)+p.enquiries=0",
    "Stale": "p.updated_at<now()-interval '30 days' and p.status='available'",
    "Sold or rented": "p.status in ('sold','rented')",
    "Price changes": "exists(select from ops_log l where l.property_id=p.id and action='Price change')",
    "Most viewed": "true",
    "Most liked": "true",
    "Most enquired": "true",
    "Most visits": "true",
}
PEOPLE = {
    "Created in 24h": "d.created_at>now()-interval '24 hours'",
    "Unverified": "not coalesce(d.phone_verified,false) and not coalesce(u.email_verified,false)",
    "Incomplete": "not d.onboarded",
    "No searches": "d.searches=0",
    "No enquiry": "d.searches>0 and d.callbacks=0",
    "Repeat views": "d.views>=2",
    "High intent": "d.score>=c.priority_score and d.agent_id is null",
    "Inactive": "d.last_active<now()-make_interval(days=>c.inactivity_days)",
    "Recently active": "true",
    "Recent logins": "u.last_auth_method_at is not null",
    "Signed in": "exists(select from ops_log where customer_id=d.id and action='Sign in')",
    "No recorded login": "u.last_auth_method_at is null",
    "Converted": "d.stage='Converted'",
    "Unassigned": "d.agent_id is null",
    "Callbacks": "d.callbacks>0",
    "Overdue": "d.due<now()",
}


async def read(db: AsyncSession, user: User, section: str, f: dict) -> dict:
    access = await scope(db, user)
    own = access["agent"]
    admin = own is None
    modules = access["modules"]
    super_admin = access["role"] == "super_admin"
    if own:
        f = {**f, "agent": own}
    if f.get("q"):
        f = {**f, "q": escape_like_pattern(f["q"])}
    if f.get("start") and f.get("end"):
        validate(f["start"] <= f["end"], "Check the date range")
    state = f.get("state", "")
    target = f.get("target")
    result = {"access": access, "at": datetime.now(UTC)}

    async def page(sql, order) -> dict:
        items = await rows(
            db, f"{sql} order by {order} limit :take offset :offset", **f, take=f["limit"] + 1
        )
        return {**result, "items": items[: f["limit"]], "more": len(items) > f["limit"]}

    if section == "access":
        return {
            **result,
            "crm": crm_access(user.id)["actions"] if admin else ["Note", "Complete"],
            "products": CORE + (PRODUCTS if "products" in modules else []),
            "agents": await rows(
                db,
                "select id,name,is_available from agents where is_active and (:aid=0 or id=:aid) order by name",
                aid=own or 0,
            ),
            "rules": (
                await rows(db, "select sla_hours,priority_score,inactivity_days from ops_config")
            )[0],
        }
    if section == "summary":
        conditions = (
            "and (e.customer_id is null or exists(select from users u where u.id=e.customer_id and u.agent_id=:own))"
            if own
            else ""
        )
        totals = await rows(
            db,
            f"""with scoped as (
        select e.*,coalesce(e.due,e.created_at+make_interval(hours=>c.sla_hours)) deadline
        from ops_events e cross join ops_config c where e.product=any(:allowed) and (:own=0 or e.agent_id=:own) {conditions}
        )
        select count(*) filter(where attention) pending,
        count(*) filter(where attention and deadline<now()) overdue,
        count(*) filter(where attention and kind='Callback') callbacks,
        count(*) filter(where kind='Visit' and status in ('requested','confirmed') and due between now() and now()+interval '24 hours') visits,
        count(*) filter(where kind='Account' and created_at>now()-interval '24 hours') accounts,
        count(*) filter(where kind='Property' and created_at>now()-interval '24 hours') listings
        from scoped""",
            own=own or 0,
            allowed=CORE + (PRODUCTS if "products" in modules else []),
        )
        return {**result, "totals": totals[0]}
    if section == "properties":
        clock = "p.updated_at" if state == "Updated" else "p.created_at"
        condition = where(
            f,
            {
                "city": "p.city",
                "agent": "p.agent_id",
                "q": "concat_ws(' ',p.title,p.locality,p.owner,p.id)",
                "product": "p.purpose",
            },
            clock,
        )
        if state:
            condition += " and (" + INVENTORY.get(state, "p.status=:state") + ")"
        order = {
            "Most viewed": "views",
            "Most liked": "likes",
            "Most enquired": "enquiries",
            "Most visits": "visits",
        }.get(state, clock)
        return await page(
            "select p.* from ops_inventory p where " + condition,
            order + " desc nulls last,p.id desc",
        )
    if section == "people":
        clock = {"Recently active": "d.last_active", "Recent logins": "u.last_auth_method_at"}.get(
            state, "d.created_at"
        )
        condition = where(
            f,
            {
                "city": "d.city",
                "agent": "d.agent_id",
                "q": "concat_ws(' ',d.full_name,d.id,d.labels,d.intent)",
                "source": "d.source",
                "platform": "d.platform",
            },
            clock,
        )
        condition += " and (" + PEOPLE.get(state, "true") + ")"
        return await page(
            """select d.id,d.full_name,d.agent_id,d.agent,d.city,d.intent,d.stage,d.created_at,d.last_active,d.score,
          d.source,d.campaign,d.platform,d.onboarded,d.phone_verified,u.email_verified,u.profile_image_url image,
          d.budget_min,d.budget_max,d.due,d.next_task,d.views,d.searches,d.callbacks,d.visits,d.bookings,
          u.last_auth_method,u.last_auth_method_at,
          (select min(created_at) from ops_log where customer_id=d.id and action='Sign in') first_recorded_login
          from customer_directory d join users u on u.id=d.id cross join ops_config c where """
            + condition,
            clock + " desc,d.id desc",
        )
    if section in ("activity", "inbox", "calendar"):
        clock = "e.due" if section == "calendar" else "e.created_at"
        condition = where(
            f,
            {
                "city": "e.city",
                "agent": "e.agent_id",
                "product": "e.product",
                "q": "concat_ws(' ',e.kind,e.label,e.status,e.ref)",
            },
            clock,
        )
        if section == "calendar":
            if not f.get("start"):
                condition += " and e.due>=date_trunc('day',now() at time zone 'Asia/Kolkata') at time zone 'Asia/Kolkata'"
            condition += " and e.due is not null and (e.product!='Inbox' or e.attention)"
        if section == "inbox":
            condition += " and e.attention"
        if state == "Overdue":
            condition += " and coalesce(e.due,e.created_at+make_interval(hours=>c.sla_hours))<now()"
        elif state == "Next 24h":
            condition += " and e.kind='Visit' and e.status in ('requested','confirmed') and e.due between now() and now()+interval '24 hours'"
        elif state:
            condition += " and e.kind=:state"
        if own:
            condition += " and (e.customer_id is null or u.agent_id=:agent)"
        order = {"calendar": "e.due", "inbox": "deadline", "activity": "e.created_at desc"}[section]
        f.update(
            staff=admin, mine=own or 0, allowed=CORE + (PRODUCTS if "products" in modules else [])
        )
        return await page(
            f"""select e.product,e.kind,e.ref,e.created_at,e.due,e.status,e.property_id,e.label,e.city,e.attention,
        case when :staff or u.agent_id=:mine then e.customer_id end customer_id,
        coalesce(e.due,e.created_at+make_interval(hours=>c.sla_hours)) deadline,
        e.agent_id,a.name agent,w.priority from ops_events e cross join ops_config c
        left join users u on u.id=e.customer_id left join agents a on a.id=e.agent_id
        left join ops_work w on e.product='Inbox' and w.id::text=e.ref
        where e.product=any(:allowed) and {condition}""",
            order + ",e.product,e.kind,e.ref desc",
        )
    if section == "property":
        return await property_profile(db, access, target, result)
    if section == "journey":
        people = await rows(
            db,
            "select * from customer_directory where id=:target and (:own=0 or agent_id=:own)",
            target=target,
            own=own or 0,
        )
        check(people)
        p = people[0]
        activity = await rows(
            db,
            """select kind,product,created_at,detail,property_id from customer_activity where user_id=:uid
            order by created_at desc limit 50""",
            uid=target,
        )
        events = await rows(
            db,
            """select kind,min(created_at) first_at,max(created_at) last_at,count(*) total,
            count(distinct (created_at at time zone 'Asia/Kolkata')::date) days from customer_activity
            where user_id=:uid group by kind order by first_at""",
            uid=target,
        )
        matches = await rows(
            db,
            """select id,title,city,base_price,bedrooms,locality from ops_inventory p
          where p.is_available and status='available' and lower(city)=lower(:city) and (:owned=0 or p.agent_id=:owned) and purpose=:intent
          and p.base_price between :low and :high and not exists(select from user_swipes s where s.user_id=:uid and s.property_id=p.id and not is_liked)
          order by p.created_at desc limit 10""",
            city=p["city"],
            intent=p["intent"],
            low=money(p["budget_min"], 0),
            high=money(p["budget_max"], 10**12),
            uid=target,
            owned=own or 0,
        )
        notes = await rows(
            db,
            """select action,detail,created_at,property_id from ops_log where customer_id=:target and
            (:staff or actor=:actor) order by id desc limit 25""",
            target=target,
            actor=user.id,
            staff=admin,
        )
        interests = await rows(
            db,
            """select p.city,count(*) views,round(avg(p.base_price)) mean_price,count(distinct p.id) properties
        from customer_events e join properties p on p.id=e.property_id where e.user_id=:uid and e.kind='View'
        group by p.city order by 2 desc limit 5""",
            uid=target,
        )
        return {
            **result,
            "person": p,
            "items": activity,
            "milestones": events,
            "matches": matches,
            "history": notes,
            "interests": interests,
        }
    if section == "team":
        check(own or "team" in modules)
        return await page(
            """select a.id,a.name,a.is_available,a.is_active,a.user_satisfaction_rating rating,t.territory,t.capacity,
        t.monthly_target,t.commission_bps,(select count(*) from customer_directory d where d.agent_id=a.id) customers,
        (select count(*) from customer_directory d where d.agent_id=a.id and d.due<now()) overdue,
        (select count(*) from visits v where v.agent_id=a.id and v.status='completed' and v.scheduled_date>=date_trunc('month',now())) completed,
        (select count(*) from agent_interactions i where i.agent_id=a.id and i.created_at>=date_trunc('month',now())) contacts,
        (select count(*) from customer_directory d where d.agent_id=a.id and stage='Converted') converted
        from agents a left join ops_team t on t.agent_id=a.id where not a.is_seed_data and """
            + where(f, {"agent": "a.id", "q": "a.name"}, "a.created_at"),
            "a.name,a.id",
        )
    if section == "work":
        work = await rows(
            db,
            """select w.* from ops_assigned_work w left join users u on u.id=w.customer_id
           where w.id=:id and (:own=0 or (w.agent_id=:own and (w.customer_id is null or u.agent_id=:own)))""",
            own=own or 0,
            id=target,
        )
        check(work)
        return {
            **result,
            "work": work[0],
            "items": await rows(
                db,
                "select action,detail,created_at,actor from ops_log where work_id=:id order by id desc",
                id=target,
            ),
        }
    if section == "market":
        condition = where(
            f, {"agent": "agent_id", "city": "city", "product": "purpose"}, "created_at"
        )
        return await page(
            """select city,locality,count(*) listings,count(*) filter(where status='available') available,
          sum(enquiries) enquiries,sum(views) views,sum(visits) visits,round(avg(base_price)) average_price,
          case when count(*) filter(where latitude is not null and longitude is not null)>=3 then round(avg(latitude)::numeric,2) end lat,
          case when count(*) filter(where latitude is not null and longitude is not null)>=3 then round(avg(longitude)::numeric,2) end lng
          from ops_inventory where city is not null and """
            + condition
            + " group by city,locality",
            "enquiries desc,city,locality",
        )
    if section == "finance":
        check("finance" in modules)
        return await finance(db, f, result, page)
    if section == "campaigns":
        check("campaigns" in modules)
        return {
            **await page("select * from ops_campaign", "created_at desc,id desc"),
            "enabled": settings.OPS_CAMPAIGNS_ENABLED and not settings.SERVERLESS_ENABLED,
        }
    check(super_admin)
    if section == "staff":
        return {
            **await page(
                """select u.id,u.full_name,u.role,u.is_active,u.agent_id,u.last_auth_method_at,
          coalesce(s.modules,array['products','team','review']) modules from users u left join ops_staff s on u.id=s.user_id
          where u.role in ('admin','agent')""",
                "u.id",
            ),
            "super_ids": settings.OPS_SUPER_ADMIN_IDS,
            "modules": MODULES,
        }
    if section == "audit":
        return await page(
            """select l.id,l.actor,l.action,l.detail,l.created_at,l.work_id,l.customer_id,l.property_id from ops_log l where """
            + where(f, {"q": "concat_ws(' ',actor,action,detail)"}, "l.created_at"),
            "l.id desc",
        )
    if section == "health":
        return {
            **result,
            "items": await rows(
                db,
                """select product,kind,status,count(*) records,max(created_at) latest from ops_events
         where product in ('Data Hub','AI','Design Studio','Tours','Support') and created_at>now()-interval '7 days'
         group by product,kind,status order by latest desc limit 100""",
            ),
            "size": (await rows(db, "select pg_database_size(current_database()) bytes"))[0][
                "bytes"
            ],
        }
    raise NotFoundException(detail="Unknown workspace")


def money(v, default):
    try:
        amount = float(v)
        return amount if 0 <= amount < 10**15 else default
    except (ValueError, TypeError):
        return default


async def property_profile(db, access, target, result) -> dict:
    own = access["agent"] or 0
    listing = await rows(
        db,
        "select * from ops_inventory where id=:id and (:own=0 or agent_id=:own)",
        id=target,
        own=own,
    )
    check(listing)
    p = listing[0]
    history = await rows(
        db,
        "select action,detail,created_at from ops_log where property_id=:id and action in ('Review','Listing change','Price change') order by id desc limit 30",
        id=target,
    )
    interest = await rows(
        db,
        """select d.id,d.full_name,a.kind,count(*) total,max(a.created_at) latest from customer_activity a
    join customer_directory d on d.id=a.user_id where a.property_id=:id and (:own=0 or d.agent_id=:own)
    group by d.id,d.full_name,a.kind order by latest desc limit 30""",
        id=target,
        own=own,
    )
    matches = await rows(
        db,
        """select id,full_name,intent,city,budget_max,score from customer_directory where
    (:own=0 or agent_id=:own) and is_active and lower(city)=lower(:city) and intent=:intent
    and case when budget_max ~ '^[0-9]{1,15}([.][0-9]+)?$' then budget_max::numeric>=:price else true end
    and case when budget_min ~ '^[0-9]{1,15}([.][0-9]+)?$' then budget_min::numeric<=:price else true end
    order by score desc,id limit 10""",
        city=p["city"],
        intent=p["purpose"],
        price=p["base_price"],
        own=own,
    )
    comparable = await rows(
        db,
        """select count(*) peers,percentile_cont(0.5) within group(order by base_price) median
    from ops_inventory where id<>:id and city=:city and purpose=:purpose and type=:type and status='available' and (:own=0 or agent_id=:own)""",
        own=own,
        **p,
    )
    return {
        **result,
        "listing": p,
        "items": interest,
        "history": history,
        "matches": matches,
        **comparable[0],
    }


async def finance(db, f, result, page) -> dict:
    bookings = where(f, {}, "created_at")
    totals = await rows(
        db,
        f"""select sum(total_amount) filter(where payment_status='paid') paid,sum(refund_amount) refunds,
    count(*) filter(where payment_status='failed') failures,
    (select sum(amount_paid) from rent_payments where status='settled' and {where(f, {}, "paid_at")}) rent,
    (select sum(amount) from expenses where {where(f, {}, "expense_date")}) expenses,
    (select sum(greatest(0, r.amount_due+coalesce(r.late_fee_assessed,0)-
      coalesce((select sum(p.amount_paid) from rent_payments p where p.charge_id=r.id and p.status='settled'),0)))
      from rent_charges r where r.status='overdue' and {where(f, {}, "due_date")}) overdue
    from bookings where {bookings}""",
        **f,
    )
    return {
        **await page(
            "select id,booking_reference,total_amount,refund_amount,payment_status,created_at from bookings where "
            + bookings,
            "created_at desc,id desc",
        ),
        "totals": {key: value or 0 for key, value in totals[0].items()},
    }


async def change(db: AsyncSession, user: User, b: Operation) -> dict:
    access = await scope(db, user)
    own = access["agent"]
    action = b.action
    actor = user.id
    aid = own or b.agent
    pid = b.property_id
    uid = b.customer
    target = b.target
    work = None
    detail = b.reason
    response: dict = {}
    required = {
        "Export": "export",
        "Review": "review",
        "Target": "team",
        "Draft": "campaigns",
        "Approve": "campaigns",
        "Cancel": "campaigns",
        "Ask": "assistant",
    }
    if action in required:
        check(required[action] in access["modules"])
    if action in ("Grant", "Rules"):
        check(access["role"] == "super_admin")
    if not own and action in ("Complete", "Contact", "Shortlist", "Export", "Create", "Update"):
        check(("Export" if action == "Export" else "Note") in crm_access(actor)["actions"])

    async def run(sql, **params):
        return await db.execute(text(sql), params)

    if own:
        check(not b.agent or own == b.agent)
    if uid:
        check(
            await rows(
                db,
                "select id from users where id=:uid and role='user' and not starts_with(supabase_user_id,'__') and (:own=0 or agent_id=:own) for update",
                uid=uid,
                own=own or 0,
            )
        )
    if pid:
        check(
            await rows(
                db,
                "select p.id from properties p join users u on p.owner_id=u.id where p.id=:pid and (:own=0 or u.agent_id=:own) for update",
                pid=pid,
                own=own or 0,
            )
        )
    if aid:
        check(await rows(db, "select id from agents where id=:aid and is_active", aid=aid))
    if action == "Create":
        if uid and aid:
            validate(
                await rows(
                    db, "select id from users where id=:uid and agent_id=:aid", uid=uid, aid=aid
                ),
                "Assign the customer to this agent first",
            )
        if pid and aid:
            validate(
                await rows(
                    db,
                    "select id from ops_inventory where id=:pid and agent_id=:aid",
                    pid=pid,
                    aid=aid,
                ),
                "Assign the listing owner to this agent first",
            )
        validate(b.title.strip(), "Title required")
        work = (
            await run(
                """insert into ops_work(category,title,priority,created_by,agent_id,customer_id,property_id,due)
        select :category,:title,:priority,:actor,:aid,:uid,:pid,coalesce(:due,now()+make_interval(hours=>sla_hours)) from ops_config returning id""",
                category=b.category,
                title=b.title,
                priority=b.priority,
                actor=actor,
                aid=aid,
                uid=uid,
                pid=pid,
                due=b.due,
            )
        ).scalar_one()
    elif action == "Update":
        w = await rows(
            db,
            "select w.* from ops_work w join ops_assigned_work a using(id) where w.id=:id and (:own=0 or a.agent_id=:own) for update of w",
            id=target,
            own=own or 0,
        )
        check(w)
        item = w[0]
        uid, pid, work = item["customer_id"], item["property_id"], target
        if pid and aid:
            check(
                await rows(
                    db,
                    "select p.id from properties p join users u on u.id=p.owner_id where p.id=:pid and u.agent_id=:aid for update",
                    pid=pid,
                    aid=aid,
                )
            )
        if uid and own:
            check(
                await rows(
                    db,
                    "select id from users where id=:uid and agent_id=:own for update",
                    uid=uid,
                    own=own,
                )
            )
        if uid and aid and not own:
            validate(
                await rows(
                    db, "select id from users where id=:uid and agent_id=:aid", uid=uid, aid=aid
                ),
                "Assign the customer to this agent first",
            )
        validate(item["status"] not in ("Approved", "Rejected", "Resolved"), "Already closed")
        if b.status in ("Approved", "Rejected"):
            validate(item["category"] in ("Payment review", "Approval"), "No approval requested")
            check("review" in access["modules"] and actor != item["created_by"])
            if item["category"] == "Payment review":
                check("finance" in access["modules"])
        if b.status == "Resolved":
            validate(
                item["category"] not in ("Approval", "Payment review"),
                "A second reviewer must approve or reject",
            )
        await run(
            "update ops_work set status=:status,agent_id=coalesce(:aid,agent_id),due=coalesce(:due,due),updated_at=now() where id=:id",
            status=b.status,
            aid=aid,
            due=b.due,
            id=target,
        )
        detail = f"{b.status} · {detail}"
    elif action == "Contact":
        validate(uid and aid, "Choose customer and agent")
        if target:
            check(
                await rows(
                    db,
                    "select id from leads where id=:target and user_id=:uid for update",
                    target=target,
                    uid=uid,
                )
            )
        await run(
            "insert into agent_interactions(agent_id,user_id,interaction_type,message) values(:aid,:uid,:channel,:message)",
            aid=aid,
            uid=uid,
            channel=b.channel.value,
            message=detail,
        )
    elif action == "Shortlist":
        validate(uid and pid, "Choose customer and property")
    elif action == "Review":
        validate(pid and b.status in ("Approved", "Rejected"), "Choose a review decision")
        detail = f"{b.status} · {detail}"
    elif action == "Complete":
        validate(uid and target, "Choose task")
        done = await run(
            """insert into customer_actions(user_id,actor,kind,value,reason,task_id)
        select user_id,:actor,'Complete',value,:reason,id from customer_actions where id=:task and kind='Task' and user_id=:uid
        on conflict(task_id) do nothing returning id""",
            actor=actor,
            reason=detail,
            uid=uid,
            task=target,
        )
        validate(done.scalar(), "Task not open")
    elif action == "Grant":
        check(
            target not in settings.OPS_SUPER_ADMIN_IDS
            and await rows(db, "select id from users where id=:uid and role='admin'", uid=target)
        )
        await run(
            "insert into ops_staff(user_id,modules) values(:uid,:modules) on conflict(user_id) do update set modules=excluded.modules,updated_at=now()",
            uid=target,
            modules=sorted(set(b.modules)),
        )
        detail = f"Admin {target} · {', '.join(b.modules)} · {detail}"
    elif action == "Rules":
        await run(
            "update ops_config set sla_hours=:sla_hours,priority_score=:priority_score,inactivity_days=:inactivity_days",
            **b.model_dump(),
        )
        detail = f"{b.sla_hours}h · {b.priority_score} points · {b.inactivity_days} days · {detail}"
    elif action == "Target":
        validate(aid, "Choose agent")
        await run(
            """insert into ops_team values(:agent,:title,:capacity,:monthly_target,:commission_bps) on conflict(agent_id)
        do update set territory=excluded.territory,capacity=excluded.capacity,monthly_target=excluded.monthly_target,commission_bps=excluded.commission_bps""",
            **b.model_dump(),
        )
        detail = f"Agent {aid} · {b.title} · {b.capacity}/{b.monthly_target}/{b.commission_bps} bps · {detail}"
    elif action == "Availability":
        check(own or "team" in access["modules"])
        validate(aid and b.available is not None, "Choose agent and availability")
        await run("update agents set is_available=:value where id=:aid", aid=aid, value=b.available)
        detail = f"Agent {aid} · {b.available} · {detail}"
    elif action == "Draft":
        validate(
            b.title.strip() and b.due and b.due > datetime.now(UTC),
            "Choose title and future send time",
        )
        target = (
            await run(
                "insert into ops_campaign(created_by,title,body,audience,due) values(:actor,:title,:reason,:audience,:due) returning id",
                actor=actor,
                **b.model_dump(),
            )
        ).scalar_one()
        detail = f"Campaign {target} · {b.audience}"
    elif action in ("Approve", "Cancel"):
        if action == "Approve":
            check(
                settings.OPS_CAMPAIGNS_ENABLED and not settings.SERVERLESS_ENABLED,
                "Campaign delivery disabled",
            )
        sql = (
            """update ops_campaign set status='Scheduled',approved_by=:actor where id=:id and status='Draft' and due>now() and created_by<>:actor"""
            if action == "Approve"
            else "update ops_campaign set status='Cancelled' where id=:id and status in ('Draft','Scheduled')"
        )
        check(
            (await run(sql + " returning id", actor=actor, id=target)).scalar(),
            "Check approval rights, status and schedule",
        )
        detail = f"Campaign {target} · {detail}"
    elif action == "Ask":
        allowed = CORE + (PRODUCTS if "products" in access["modules"] else [])
        counts = await rows(
            db,
            """select product,kind,count(*) pending,count(*) filter(where coalesce(due,created_at+make_interval(hours=>c.sla_hours))<now()) overdue
        from ops_events cross join ops_config c where attention and product=any(:allowed) group by product,kind order by overdue desc,pending desc""",
            allowed=allowed,
        )
        response["items"] = counts
        if settings.AGNES_AI_API_KEY and counts and b.title == "Summarize":
            from app.services.ai_agent.agent_service import _agnes_client

            try:
                # Only send controlled labels and counts. Never include staff text.
                reply = (
                    await _agnes_client()
                    .with_options(max_retries=0, timeout=10)
                    .chat.completions.create(
                        model=settings.AGNES_TEXT_MODEL,
                        messages=[
                            {
                                "role": "user",
                                "content": "Recommend the first two queues to review in 60 words using only these counts. "
                                + str(counts),
                            }
                        ],
                        max_tokens=150,
                    )
                )
                content = reply.choices[0].message.content if reply.choices else None
                if isinstance(content, str) and content.strip():
                    response["summary"] = content.strip()
            except Exception:
                logger.warning("Operations summary unavailable")
    elif action != "Export":
        validate(False, "Unknown operation")
    await run(
        "insert into ops_log(actor,action,detail,work_id,property_id,customer_id,lead_id) values(:actor,:action,:detail,:work,:pid,:uid,:lead)",
        lead=target if action == "Contact" else None,
        actor=actor,
        action=action,
        detail=detail,
        work=work,
        pid=pid,
        uid=uid,
    )
    await db.commit()
    return {**response, "id": work or target}


async def claim_campaign(db: AsyncSession) -> list[dict]:
    return await rows(
        db,
        "select * from ops_campaign where status='Scheduled' and due<=now() order by due,id limit 1 for update skip locked",
    )


async def send_campaign() -> None:
    """Claim one due run at a time. Never replay a partially delivered batch."""
    if not settings.OPS_CAMPAIGNS_ENABLED or settings.SERVERLESS_ENABLED:
        return
    async with get_bg_session_factory()() as db:
        await db.execute(
            text(
                "update ops_campaign set status='Needs review' where status='Dispatching' and claimed_at<now()-interval '1 hour'"
            )
        )
        await db.commit()
        due = await claim_campaign(db)
        if not due:
            return
        job = due[0]
        eligible = await rows(
            db,
            """select u.id from users u left join ops_staff s on u.id=s.user_id where u.id=any(:ids)
        and u.is_active and u.role='admin' and (u.id=any(cast(:roots as bigint[])) or 'campaigns'=any(s.modules))""",
            ids=[job["created_by"], job["approved_by"]],
            roots=settings.OPS_SUPER_ADMIN_IDS,
        )
        audience = {
            "New": "last_active>=created_at and d.created_at>=now()-interval '7 days'",
            "Inactive": PEOPLE["Inactive"],
            "High intent": "d.score>=c.priority_score",
            "Incomplete onboarding": PEOPLE["Incomplete"],
        }
        recipients = (
            await rows(
                db,
                "select d.id from customer_directory d cross join ops_config c where d.is_active and "
                + audience[job["audience"]]
                + " order by d.last_active desc,d.id limit 100",
            )
            if len(eligible) == 2
            else []
        )
        ids = await promotion_slots(db, [r["id"] for r in recipients])
        if ids:
            await db.execute(
                text("""insert into customer_actions(user_id,actor,kind,value,reason)
              select id,:actor,'Notify',:title,:reason from users where id=any(:ids)"""),
                {
                    "ids": ids,
                    "actor": job["approved_by"],
                    "title": job["title"],
                    "reason": f"Scheduled campaign #{job['id']}",
                },
            )
        await db.execute(
            text(
                "update ops_campaign set claimed_at=now(),status=:status,requested=:n where id=:id"
            ),
            {
                "status": "Dispatching" if ids else "Skipped",
                "n": len(ids),
                "id": job["id"],
            },
        )
        await db.commit()
        if not ids:
            return
        try:
            sent = await dispatch_notification_to_users(
                db,
                user_db_ids=ids,
                type_key="promotion_generic",
                title=job["title"],
                body=job["body"],
            )
            await db.execute(
                text("update ops_campaign set status='Processed',processed=:n where id=:id"),
                {"n": sent["succeeded"], "id": job["id"]},
            )
        except Exception:
            logger.exception("Campaign dispatch failed")
            await db.rollback()
            await db.execute(
                text("update ops_campaign set status='Failed' where id=:id"), {"id": job["id"]}
            )
        await db.commit()


async def design_event(action: str, success: bool) -> None:
    if not settings.DESIGN_EVENTS_ENABLED:
        return
    try:
        async with get_bg_session_factory()() as db:
            await db.execute(
                text("insert into ops_log(action,detail) values(:action,:detail)"),
                {"action": action, "detail": "Succeeded" if success else "Failed"},
            )
            await db.commit()
    except Exception:
        logger.warning("Design telemetry unavailable")
