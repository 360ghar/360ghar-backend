-- Staff-only, direct access is restricted to the service connection.
create table ops_staff (
 user_id bigint primary key references users on delete cascade,
 modules text[] not null,
 updated_at timestamptz not null default now()
);
create table ops_team (
 agent_id bigint primary key references agents on delete cascade,
 territory text not null, capacity integer not null check(capacity>=0),
 monthly_target integer not null check(monthly_target>=0),
 commission_bps integer not null check(commission_bps between 0 and 10000)
);
create table ops_work (
 id bigint generated always as identity primary key,
 category text not null, title text not null, priority text not null,
 created_by bigint references users on delete set null,
 agent_id bigint references agents on delete set null,
 customer_id bigint references users on delete cascade,
 property_id bigint references properties on delete cascade,
 due timestamptz not null, status text not null default 'Open',
 created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index ops_pending on ops_work(agent_id,status,due);
-- Assigned work follows current record ownership. A conflict stays with admins.
create view ops_assigned_work with (security_invoker=true) as
 select w.id,w.category,w.title,w.priority,w.created_by,w.customer_id,w.property_id,
 w.due,w.status,w.created_at,w.updated_at,
 case when w.agent_id is null then null
      when w.customer_id is not null and w.property_id is not null and c.agent_id is distinct from o.agent_id then null
      when w.customer_id is not null then c.agent_id
      when w.property_id is not null then o.agent_id
      else w.agent_id end agent_id
 from ops_work w left join users c on c.id=w.customer_id
 left join properties p on p.id=w.property_id left join users o on o.id=p.owner_id;
create table ops_log (
 id bigint generated always as identity primary key, actor bigint references users on delete set null,
 action text not null, detail text not null,
 lead_id bigint references leads on delete cascade,
 work_id bigint references ops_work on delete cascade,
 property_id bigint references properties on delete cascade,
 customer_id bigint references users on delete cascade,
 created_at timestamptz not null default now()
);
create index ops_log_lead on ops_log(lead_id) where lead_id is not null;
create index ops_log_time on ops_log(created_at desc);
create index ops_log_property on ops_log(property_id,id desc);
create index ops_log_customer on ops_log(customer_id,id desc);
create table ops_campaign (
 id bigint generated always as identity primary key, created_by bigint references users on delete set null,
 title text not null, body text not null, audience text not null, due timestamptz not null,
 status text not null default 'Draft', approved_by bigint references users on delete set null,
 claimed_at timestamptz, requested integer, processed integer, created_at timestamptz not null default now()
);
create table ops_config (
 id boolean primary key default true check(id),
 sla_hours integer not null default 24 check(sla_hours between 1 and 720),
 priority_score integer not null default 20 check(priority_score between 1 and 100),
 inactivity_days integer not null default 30 check(inactivity_days between 1 and 365)
);
insert into ops_config default values;

create function ops_history() returns trigger language plpgsql set search_path=public,pg_temp as $$
begin
 if tg_table_name='users' then
  if starts_with(new.supabase_user_id,'__deleted__') then
   delete from ops_work where customer_id=new.id;
   delete from ops_log where customer_id=new.id;
   delete from ops_staff where user_id=new.id;
  elsif new.last_auth_method_at is distinct from old.last_auth_method_at and new.last_auth_method_at is not null then
   insert into ops_log(action,detail,customer_id) values('Sign in',coalesce(new.last_auth_method::text,'Unknown'),new.id);
  end if;
 elsif old.base_price is distinct from new.base_price or old.status is distinct from new.status then
  insert into ops_log(action,detail,property_id) values(case when old.base_price is distinct from new.base_price then 'Price change' else 'Listing change' end,
   concat(old.status,' → ',new.status,' · ₹',old.base_price,' → ₹',new.base_price),new.id);
 end if;
 return new;
end $$;
create trigger ops_user_update after update of supabase_user_id,last_auth_method_at on users for each row execute function ops_history();
create trigger ops_property_update after update of status,base_price on properties for each row execute function ops_history();

create view ops_inventory with (security_invoker=true) as
 select p.id,p.title,p.created_at,p.updated_at,p.city,p.locality,p.purpose::text purpose,p.property_type::text type,
 p.status::text status,p.base_price,p.owner_id,u.full_name owner,u.agent_id,a.name agent,
 coalesce(nullif(p.main_image_url,''),photo.image_url) image,
 coalesce(nullif(p.virtual_tour_url,''),nullif(p.video_tour_url,'')) is not null or
 exists(select from tours t where t.property_id=p.id and t.deleted_at is null) has_tour,
 p.view_count views,p.like_count likes,p.interest_count interests,p.area_sqft,p.bedrooms,
 p.latitude,p.longitude,p.is_available,p.is_managed,
 (select count(*) from leads where property_id=p.id) enquiries,
 (select count(*) from visits where property_id=p.id) visits,
 (select count(*) from bookings where property_id=p.id) bookings,
 exists(select from properties dup where dup.id<>p.id and dup.owner_id=p.owner_id
 and lower(dup.title)=lower(p.title) and dup.city=p.city and not dup.is_seed_data) possible_duplicate
 from properties p join users u on u.id=p.owner_id left join agents a on a.id=u.agent_id
 left join lateral (select image_url from property_images where property_id=p.id order by is_main_image desc,id limit 1) photo on true
 where not p.is_seed_data and not starts_with(u.supabase_user_id,'__');

create view ops_events with (security_invoker=true) as
 select 'Visits' product,'Visit' kind,v.id::text ref,v.created_at,v.scheduled_date due,v.status::text status,
 v.user_id customer_id,v.property_id,v.agent_id,p.title label,p.city,
 null::numeric amount,v.status in ('requested','reschedule_suggested') or (v.status='confirmed' and v.scheduled_date<now()) attention
 from visits v join properties p on p.id=v.property_id
 union all select 'Stays','Booking',b.id::text,b.created_at,b.check_in_date::timestamptz,
 concat(b.booking_status,' · ',b.payment_status),b.user_id,b.property_id,u.agent_id,b.booking_reference,p.city,b.total_amount,
 b.booking_status='pending' or b.payment_status='failed' from bookings b join users u on u.id=b.user_id join properties p on p.id=b.property_id
 union all select 'Ghar','Property',p.id::text,p.created_at,null,p.status::text,null,p.id,u.agent_id,p.title,p.city,null,
 p.main_image_url is null and not exists(select from property_images i where i.property_id=p.id)
 from properties p join users u on u.id=p.owner_id where not p.is_seed_data and not starts_with(u.supabase_user_id,'__')
 union all select 'Customers','Account',id::text,created_at,null,case when is_verified then 'Verified' else 'Unverified' end,
 id,null,agent_id,full_name,preferences#>>'{location_preference,0}',null,false from users where role='user' and not is_seed_data and not starts_with(supabase_user_id,'__')
 union all select 'Customers','Callback',l.id::text,l.created_at,null,l.source,l.user_id,l.property_id,u.agent_id,
 coalesce(p.title,'Callback request'),p.city,null,not exists(select from ops_log i where i.lead_id=l.id and i.action='Contact' and i.customer_id=l.user_id)
 from leads l left join users u on u.id=l.user_id left join properties p on p.id=l.property_id
 union all select 'Customers','Follow-up',c.id::text,c.created_at,c.due,'Open',c.user_id,null,u.agent_id,c.value,null,null,true
 from customer_actions c join users u on u.id=c.user_id where c.kind='Task' and not exists(select from customer_actions d where d.task_id=c.id)
 union all select 'Team','Interaction',id::text,created_at,null,interaction_type,user_id,null,agent_id,'Customer contact',null,null,false from agent_interactions
 union all select 'Management','Maintenance',m.id::text,m.created_at,m.scheduled_for,m.request_status::text,null,m.property_id,m.assigned_agent_id,m.title,p.city,m.actual_cost,m.closed_at is null and m.completed_at is null from maintenance_requests m join properties p on p.id=m.property_id
 union all select 'Management','Rent',r.id::text,r.created_at,r.due_date::timestamptz,r.status::text,null,r.property_id,null,p.title,p.city,r.amount_due,r.status='overdue' from rent_charges r join properties p on p.id=r.property_id
 union all select 'Flatmates','Report',id::text,created_at,null,status::text,null,property_id,null,reason::text,null,null,status::text='open' from user_reports
 union all select 'Flatmates','Match',id::text,created_at,null,status::text,null,null,null,'Flatmate match',null,null,false from user_matches
 union all select 'Tours','Tour',id::text,created_at,null,status::text,null,property_id,null,title,null,null,false from tours where deleted_at is null
 union all select 'Tours','Capture',id::text,created_at,null,status::text,null,null,null,title,null,null,lower(status::text)='failed' from capture_sessions
 union all select 'AI','Processing',id::text,created_at,null,status::text,null,null,null,job_type::text,null,null,lower(status::text)='failed' from ai_jobs
 union all select 'AI','Conversation',id::text,created_at,null,'Started',null,null,null,'Assistant session',null,null,false from ai_conversations
 union all select 'Data Hub','Import',id::text,started_at,null,status::text,null,null,null,concat(scraper_name,' · ',records_upserted,' saved · ',records_failed,' failed'),null,null,records_failed>0 or lower(status::text)='failed' from scraper_runs
 union all select 'Data Hub','Auction',id::text,created_at,auction_date::timestamptz,case when is_active then 'Active' else 'Inactive' end,null,null,null,bank_name,city,reserve_price,false from bank_auctions
 union all select 'Data Hub','RERA',id::text,created_at,null,status::text,null,null,null,project_name,district,null,false from rera_projects
 union all select 'Content','Post',id::text,created_at,scheduled_at,status::text,null,null,null,title,null,null,false from blog_posts
 union all select 'Support','Bug',id::text,created_at,null,status::text,null,null,null,title,null,null,resolved_at is null from bug_reports
 union all select 'Inbox',w.category,w.id::text,w.created_at,w.due,w.status,w.customer_id,w.property_id,w.agent_id,w.title,p.city,null,w.status not in ('Resolved','Rejected','Approved')
 from ops_assigned_work w left join properties p on p.id=w.property_id
 union all select case when starts_with(l.action,'Design ') then 'Design Studio' else 'History' end,l.action,l.id::text,l.created_at,null,l.detail,l.customer_id,l.property_id,null,l.action,null,null,l.detail='Failed' from ops_log l where l.action in ('Design generation','Design staging','Sign in','Listing change','Price change');

do $$ declare t text; r text; begin
 foreach t in array array['ops_config','ops_staff','ops_team','ops_log','ops_work','ops_campaign','ops_assigned_work','ops_inventory','ops_events'] loop
 if t not in ('ops_assigned_work','ops_inventory','ops_events') then execute 'alter table '||quote_ident(t)||' enable row level security'; end if;
 execute 'revoke all on '||quote_ident(t)||' from public';
 foreach r in array array['anon','authenticated'] loop
 if exists(select from pg_roles where rolname=r) then execute 'revoke all on '||quote_ident(t)||' from '||quote_ident(r); end if;
 end loop;
 end loop;
end $$;
