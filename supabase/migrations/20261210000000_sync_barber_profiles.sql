begin;

-- Called after Auth inserts a barber. The profile shares the account's ID.
create or replace function public.create_barber_profile()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into public.barber_profiles (user_id, username)
    values (new.id, new.raw_app_meta_data ->> 'barber_username');
    return new;
end;
$$;

revoke all on function public.create_barber_profile() from public, anon, authenticated;

-- Replace the trigger if it was already installed through the SQL Editor.
drop trigger if exists create_barber_profile_after_signup on auth.users;
create trigger create_barber_profile_after_signup
after insert on auth.users
for each row
when (new.raw_app_meta_data ->> 'barber_username' is not null)
execute function public.create_barber_profile();

-- Fill gaps from earlier signups. Existing profile IDs keep their current names.
insert into public.barber_profiles (user_id, username)
select id, raw_app_meta_data ->> 'barber_username'
from auth.users
where raw_app_meta_data ->> 'barber_username' is not null
on conflict (user_id) do nothing;

commit;
