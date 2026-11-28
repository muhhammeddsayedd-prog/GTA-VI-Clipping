-- Anthropic fallback account (owner decision 2026-11-28): when a call fails on the main account after its
-- three attempts, it is sent to a second Anthropic account (ANTHROPIC_FALLBACK_API_KEY, same models). This
-- setting is the kill switch; without the key the fallback is off whatever it says. Idempotent.
insert into settings (key, value, description) values
  ('ai.fallback_enabled', 'true'::jsonb,
   'Send an Anthropic call that failed on the main account to the fallback account (ANTHROPIC_FALLBACK_API_KEY). Off without the key.')
on conflict (key) do nothing;
