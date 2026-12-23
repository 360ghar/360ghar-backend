-- Service-only data. No direct client access, including via PostgREST.
create table customer_events (
 id bigint generated always as identity primary key,
 user_id bigint not null references users(id) on delete cascade,
 created_at timestamptz not null default now(),
 product text not null, platform text not null, kind text not null,
 property_id bigint references properties(id) on delete set null,
 source text, medium text, campaign text, content text, term text, landing text, referral text,
 intent text
);
create index customer_history on customer_events(user_id, created_at desc, id desc);
create index customer_recent on customer_events(created_at desc);
create table customer_actions (
 id bigint generated always as identity primary key,
 user_id bigint not null references users(id) on delete cascade,
 actor bigint references users(id) on delete set null,
 created_at timestamptz not null default now(),
 kind text not null, value text not null, reason text not null, due timestamptz,
 task_id bigint references customer_actions(id) on delete cascade unique
);
create index customer_actions_history on customer_actions(user_id,kind,id desc);
create index customer_actions_recent on customer_actions(created_at desc);
alter table customer_actions enable row level security;
alter table customer_events enable row level security;
revoke all on customer_events, customer_actions from public;

-- Bounded operator-configurable points. Changes affect current scores only.
create table customer_weights (
 singleton boolean primary key default true check(singleton),
 callback integer not null default 20 check(callback between 0 and 100),
 visit integer not null default 25 check(visit between 0 and 100),
 liked integer not null default 5 check(liked between 0 and 25),
 onboarding integer not null default 10 check(onboarding between 0 and 100),
 inactive integer not null default 15 check(inactive between 0 and 100)
);
insert into customer_weights default values;
alter table customer_weights enable row level security;
revoke all on customer_weights from public;

-- Preferences are written by multiple clients. Record transitions once, at the source.
create function customer_preference_event() returns trigger language plpgsql set search_path=public,pg_temp as $$
begin
 if starts_with(new.supabase_user_id,'__deleted__') then
  delete from customer_events where user_id=new.id;
  delete from customer_actions where user_id=new.id;
  update customer_actions set actor=null where actor=new.id;
 elsif new.role='user' and new.preferences->>'purpose' is distinct from old.preferences->>'purpose' then
  insert into customer_events(user_id,kind,product,platform,intent)
  values(new.id,'Intent','Ghar','account',case when new.preferences->>'purpose' in ('rent','buy','short_stay') then new.preferences->>'purpose' end);
 end if;
 return new;
end $$;
create trigger customer_preference_change after update of preferences,supabase_user_id on users
 for each row execute function customer_preference_event();

create view customer_activity with (security_invoker=true) as
select id user_id, created_at, 'Signup' kind, 'Account' product, null::bigint property_id, id::text ref, null::text detail from users
union all select user_id, created_at, kind, product, property_id, id::text, concat_ws(' · ',platform,source,campaign,intent) from customer_events
union all select user_id, created_at,'Search','Ghar',null,id::text,concat_ws(' · ',search_location,search_type,results_count||' results') from user_search_history
union all select user_id,created_at,case when is_liked then 'Liked' else 'Passed' end,case when target_user_id is null then 'Ghar' else 'Flatmates' end,property_id,id::text,null from user_swipes
union all select user_id,created_at,'Callback','Ghar',property_id,id::text,source from leads where user_id is not null
union all select user_id,created_at,'Visit','Ghar',property_id,id::text,status::text||' · '||to_char(scheduled_date at time zone 'Asia/Kolkata','DD Mon YYYY HH24:MI')||' IST' from visits
union all select user_id,created_at,'Booking','Stays',property_id,id::text,concat_ws(' · ',booking_status,payment_status,'₹'||total_amount) from bookings
union all select user_id,created_at,'Tour created','Tours',property_id,id::text,null from tours
union all select viewer_user_id,created_at,'Profile view','Flatmates',context_property_id,id::text,null from flatmate_profile_view_events
union all select user_id,created_at,'Tour activity','Tours',null,id::text,event_type from tour_analytics_events where user_id is not null
union all select tenant_user_id,created_at,'Maintenance','PM',property_id,id::text,request_status::text from maintenance_requests where tenant_user_id is not null
union all select user_id,created_at,'Contact','CRM',null,id::text,interaction_type from agent_interactions;

create view customer_directory with (security_invoker=true) as
with activity as (
 select user_id,max(created_at) last_active,
 count(*) filter(where kind='Callback') callbacks,
 count(*) filter(where kind='Visit') visits,
 count(*) filter(where kind='Booking') bookings,
 count(*) filter(where kind='Search') searches,
 count(*) filter(where kind='Liked') likes,
 count(*) filter(where kind='View') views,
 bool_or(kind='Callback') filter(where created_at>=now()-interval '30 days') recent_callback,
 bool_or(kind='Visit') filter(where created_at>=now()-interval '30 days') recent_visit,
 count(distinct property_id) filter(where kind='Liked' and created_at>=now()-interval '30 days') recent_likes
 from customer_activity where product!='CRM' group by user_id
), base as (
 select u.id,u.full_name,u.created_at,u.is_active,u.phone_verified,u.agent_id,a.name agent,
 u.preferences->>'budget_min' budget_min,u.preferences->>'budget_max' budget_max,
 coalesce(u.preferences#>>'{location_preference,0}',u.flatmates_city) city,
 (u.estate_onboarding_completed or u.flatmates_onboarding_completed or u.stays_onboarding_completed) onboarded,
 coalesce(first_touch.source,'Unknown') source, first_touch.campaign, latest.platform,
 coalesce(manual.value,u.preferences->>'purpose',declared.intent,u.flatmates_mode::text,
 case when x.bookings>0 then 'short_stay' end,'Unknown') intent,
 coalesce(stage.value,'New') stage, stage.created_at stage_at,
 tags.labels, task.due, task.value next_task, x.*,
 case when x.recent_callback then w.callback else 0 end callback_points,
 case when x.recent_visit then w.visit else 0 end visit_points,
 least(x.recent_likes,4)*w.liked like_points,
 case when u.estate_onboarding_completed or u.flatmates_onboarding_completed or u.stays_onboarding_completed then w.onboarding else 0 end onboarding_points,
 case when x.last_active<now()-interval '30 days' then -w.inactive else 0 end inactivity_points
 from users u cross join customer_weights w join activity x on x.user_id=u.id left join agents a on a.id=u.agent_id
 left join lateral (select source,campaign from customer_events where user_id=u.id and source is not null order by created_at,id limit 1) first_touch on true
 left join lateral (select platform from customer_events where user_id=u.id and platform!='account' order by created_at desc,id desc limit 1) latest on true
 left join lateral (select intent from customer_events where user_id=u.id and kind='Intent' order by created_at desc,id desc limit 1) declared on true
 left join lateral (select value from customer_actions where user_id=u.id and kind='Intent' order by id desc limit 1) manual on true
 left join lateral (select value,created_at from customer_actions where user_id=u.id and kind='Stage' order by id desc limit 1) stage on true
 left join lateral (select string_agg(value,', ' order by value) labels from
 (select distinct on(value) value,kind from customer_actions where user_id=u.id and kind in ('Tag','Untag') order by value,id desc) t where kind='Tag') tags on true
 left join lateral (select due,value from customer_actions t where t.user_id=u.id and kind='Task' and not exists(select from customer_actions done where done.task_id=t.id) order by due,t.id limit 1) task on true
 where u.role='user' and not u.is_seed_data and not starts_with(u.supabase_user_id,'__')
)
select *,least(100,greatest(0,callback_points+visit_points+like_points+inactivity_points+onboarding_points)) score from base;

revoke all on customer_activity,customer_directory from public;
do $$ declare r text; begin
 foreach r in array array['anon','authenticated'] loop
 if exists(select from pg_roles where rolname=r) then
 execute 'revoke all on customer_events,customer_actions,customer_activity,customer_directory,customer_weights from '||quote_ident(r);
 end if;
 end loop;
end $$;
