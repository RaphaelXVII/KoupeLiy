-- Each barber has one profile linked to their Supabase Auth account.
create table public.barber_profiles (
    user_id uuid primary key references auth.users(id) on delete cascade,
    username text not null unique
        check (username collate "C" ~ '^[a-z0-9_]{3,30}$')
);

-- Access through the Data API requires an explicit row-level policy.
alter table public.barber_profiles enable row level security;
