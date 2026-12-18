-- MediMind — Supabase schema
-- Run this ONCE: Supabase dashboard -> SQL Editor -> New query -> paste -> Run.
-- Safe to re-run (uses IF NOT EXISTS / DROP POLICY IF EXISTS).
--
-- Security model: every table has Row Level Security (RLS) ON and policies that
-- only let a signed-in user read/write THEIR OWN rows (auth.uid() = user_id).
-- The browser only ever uses the public "publishable/anon" key, so RLS is the
-- thing protecting health data. Do not disable it.

-- ---------- 1. Health profile (one row per user) ----------
create table if not exists public.profiles (
  user_id            uuid primary key references auth.users(id) on delete cascade,
  full_name          text,
  date_of_birth      date,
  blood_group        text,
  allergies          text,
  conditions         text,
  current_medicines  text,
  emergency_name     text,
  emergency_phone    text,
  updated_at         timestamptz not null default now()
);

-- ---------- 2. Medication schedule (synced across devices) ----------
create table if not exists public.schedules (
  user_id           uuid not null references auth.users(id) on delete cascade,
  id                text not null,            -- same id the app uses locally
  medicine          text not null,
  date              date not null,
  time              text not null,            -- 'hh:mm AM/PM'
  day               text,
  instruction       text,
  datetime_display  text,
  taken             boolean not null default false,
  created_at        timestamptz not null default now(),
  primary key (user_id, id)
);
create index if not exists schedules_user_date_idx on public.schedules (user_id, date);

-- ---------- 3. Scan history (text only — photos are NOT stored) ----------
create table if not exists public.scan_history (
  id                 uuid primary key default gen_random_uuid(),
  user_id            uuid not null references auth.users(id) on delete cascade,
  created_at         timestamptz not null default now(),
  matched            boolean not null default false,
  medicine_name      text,
  matched_from_text  text,
  raw_text           text
);
create index if not exists scan_history_user_idx on public.scan_history (user_id, created_at desc);

-- ---------- 4. Row Level Security ----------
alter table public.profiles     enable row level security;
alter table public.schedules    enable row level security;
alter table public.scan_history enable row level security;

drop policy if exists "own profile"  on public.profiles;
create policy "own profile" on public.profiles
  for all to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

drop policy if exists "own schedules" on public.schedules;
create policy "own schedules" on public.schedules
  for all to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

drop policy if exists "own scans" on public.scan_history;
create policy "own scans" on public.scan_history
  for all to authenticated
  using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- Anonymous (not signed in) visitors get no access at all.
revoke all on public.profiles, public.schedules, public.scan_history from anon;
grant  select, insert, update, delete on public.profiles, public.schedules, public.scan_history to authenticated;

-- ---------- 5. Auto-create an empty profile row when someone signs up ----------
create or replace function public.handle_new_user()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  insert into public.profiles (user_id, full_name)
  values (new.id, new.raw_user_meta_data ->> 'full_name')
  on conflict (user_id) do nothing;
  return new;
end;
$$;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created
  after insert on auth.users
  for each row execute function public.handle_new_user();
