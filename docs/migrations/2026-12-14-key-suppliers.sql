-- 2026-12-14, launch gate 11: each API key's supplier allow list (presets are removed).
--
-- SOURCE OF TRUTH: fugal-web supabase/schema.sql, section "api_keys: the supplier list
-- (2026-12-14, launch gate 11)". The web database's schema lives there and is applied from
-- there at the schema step; the gateway repo never applies this file. What follows is a copy
-- of that section, unchanged (taken from fugal-web main d8493a7), kept here so a gateway reviewer
-- can read what the gateway's FUGAL_GATEWAY_KEY_SUPPLIERS=1 lookup expects. If the two ever
-- differ, fugal-web's schema.sql wins: copy it here again. The web version adds one rule this
-- file's first draft lacked: an item holding a comma ('{"a,b"}') is refused (the gateway
-- also refuses such an item when it reads the list: auth/principal.py _SUPPLIER_ID, 503 for
-- that key, never "every supplier"). Re-runnable. Comments below that say "above" or "this
-- file" mean fugal-web's schema.sql.
--
-- ORDER: 1) apply fugal-web's schema.sql (this section) in the web database; 2) set
-- FUGAL_GATEWAY_KEY_SUPPLIERS=1 on the gateway (it needs FUGAL_GATEWAY_KEY_SETTINGS=1) and
-- restart serve; 3) ship the site build that edits the list. With the switch on and the
-- column missing, every API-key lookup fails (503), so step 2 never comes before step 1.

-- ---------- api_keys: the supplier list (2026-12-14, launch gate 11) ----------
-- Presets are gone at the launch (owner, 2026-12-13): each key carries its own list of the
-- suppliers that may serve its requests instead. The gateway reads it with the key's other
-- settings when FUGAL_GATEWAY_KEY_SUPPLIERS=1 (fugal-gateway docs/WEB_CONTRACT.md, "Supplier list
-- per key"); the API keys page edits it (public/assets/settings.js, keys.astro at the launch).
-- Drafted in fugal-gateway docs/migrations/2026-12-14-key-suppliers.sql (pull request #32); this
-- file is the source of truth for the database, and the block below is that draft in this file's
-- place, word for word in what it does.
--   allowed_suppliers IS NULL   every supplier may serve the key's requests, including ones
--                               added later (the default, and what "Allow all" stores).
--   allowed_suppliers = '{a,b}' only suppliers a and b (the ids in GET /v1/prices
--                               key_suppliers[].id). A supplier added later is NOT allowed
--                               until the owner ticks it.
--   an empty array              refused by the check below (the page never sends one). The
--                               gateway also reads one as "no supplier" (every request 400
--                               no_allowed_supplier, nothing called), never as "every supplier".
-- An id that no supplier has (one removed from the catalogue) allows nothing and does no harm.
-- RELEASE ORDER (the gateway's, and it matters): 1) apply this file; 2) set
-- FUGAL_GATEWAY_KEY_SUPPLIERS=1 (it needs FUGAL_GATEWAY_KEY_SETTINGS=1) with the gateway release
-- and restart it; 3) ship the launch build of the site. With the switch on and this column
-- missing, every API-key lookup fails (503), so step 2 never comes before step 1. With the
-- switch off the gateway never reads the column and every key may use every supplier.
-- NOT APPLIED to any database by the change that added it (fugal-web, 2026-12-14).
alter table public.api_keys
  add column if not exists allowed_suppliers text[];

-- At least one id, at most 64, one dimension, no null item, each id lower-case letters, digits,
-- '.', '_' or '-' (1 to 64 characters, starting with a letter or digit): the same shape the
-- gateway accepts (auth/principal.py _SUPPLIER_ID) and the page reads (src/scripts/prices.ts
-- SUPPLIER_ID). A CHECK cannot hold a subquery, so the ids are joined with commas and the text
-- checked in one expression; and since an item holding a comma ('{"a,b"}') would read as two
-- good ids there, the joined text must split back into exactly as many items as the list has
-- (a change from the gateway's draft, which let that one through; supabase/tests/
-- test_site_redesign.sh tries it).
do $$
begin
  if not exists (select 1 from pg_constraint where conrelid = 'public.api_keys'::regclass
                  and conname = 'api_keys_allowed_suppliers_check') then
    alter table public.api_keys add constraint api_keys_allowed_suppliers_check
      check (
        allowed_suppliers is null
        or (
          array_ndims(allowed_suppliers) = 1
          and cardinality(allowed_suppliers) between 1 and 64
          and array_position(allowed_suppliers, null) is null
          and array_to_string(allowed_suppliers, ',')
              ~ '^[a-z0-9][a-z0-9._-]{0,63}(,[a-z0-9][a-z0-9._-]{0,63})*$'
          and cardinality(string_to_array(array_to_string(allowed_suppliers, ','), ','))
              = cardinality(allowed_suppliers)
        )
      );
  end if;
end $$;

-- The owner edits the list from the API keys page; RLS api_keys_update_own still limits the rows
-- to the owner's. Added to the grant above (name, preset, spend_limit_micro): the preset grant is
-- left in place so the page before the launch keeps saving until the launch build ships; the
-- gateway no longer reads preset.
grant update (allowed_suppliers) on public.api_keys to authenticated;

-- Mint a key WITH its supplier list (the launch's Create key card: every box ticked sends no
-- list, so NULL is stored). Replaces the three-argument create_api_key(text, text, bigint) above:
-- dropped, then re-created with one more argument that defaults to NULL, so a call naming only
-- p_name, p_preset or p_spend_limit_micro still works and there is never a second overload for
-- PostgREST to find ambiguous. p_preset is kept (stored, never read by the gateway) so the page
-- before the launch keeps working; drop it once no caller sends it. The check above refuses a bad
-- list, and the whole insert with it: a key is never minted without the list asked for.
drop function if exists public.create_api_key(text, text, bigint);
create or replace function public.create_api_key(
  p_name              text   default 'Default',
  p_preset            text   default null,
  p_spend_limit_micro bigint default null,
  p_allowed_suppliers text[] default null
)
returns text language plpgsql security definer set search_path = public, extensions as $$
declare
  v_key text;
  v_uid uuid := auth.uid();
begin
  if v_uid is null then
    raise exception 'not signed in';
  end if;
  -- Cap key count. Unbounded minting is both an abuse vector and a support burden.
  if (select count(*) from public.api_keys where user_id = v_uid and revoked_at is null) >= 20 then
    raise exception 'too many active keys (max 20) — revoke one first';
  end if;
  -- 32 bytes of CSPRNG. base64url-ish: strip the chars that break shell copy-paste and URLs.
  v_key := 'sk-fugal-' || translate(encode(extensions.gen_random_bytes(32), 'base64'), '+/=', 'xyz');
  insert into public.api_keys
    (user_id, key_hash, key_prefix, name, preset, spend_limit_micro, allowed_suppliers)
  values (v_uid,
          encode(extensions.digest(v_key, 'sha256'), 'hex'),
          left(v_key, 14),
          coalesce(nullif(trim(p_name), ''), 'Default'),
          p_preset,
          p_spend_limit_micro,
          p_allowed_suppliers);
  return v_key;
end; $$;
revoke execute on function public.create_api_key(text, text, bigint, text[]) from public, anon;
grant execute on function public.create_api_key(text, text, bigint, text[]) to authenticated;

-- NOT done here, an owner decision (fugal-gateway pull request #32): keys that existed at the
-- 2026-12-07 schema step were set to preset 'direct' (schema_steps 'existing_keys_direct_only',
-- above). The gateway no longer reads preset, so those keys may now be served by every supplier.
-- To keep such a key off marketplaces and resellers instead, give it an explicit list, for
-- example (today's direct suppliers; check GET /v1/prices key_suppliers first):
--   update public.api_keys set allowed_suppliers = '{venice,openrouter}'
--    where preset = 'direct' and allowed_suppliers is null and revoked_at is null;
