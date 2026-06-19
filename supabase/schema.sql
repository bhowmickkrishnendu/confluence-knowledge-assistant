-- =============================================================================
-- Confluence RAG - Supabase schema
-- Run this in the Supabase SQL editor (or via the CLI) once per project.
--
-- The backend connects with the SERVICE ROLE key, which bypasses Row Level
-- Security, so these tables work for the API regardless of the RLS policies.
-- The policies below additionally let an authenticated user read their OWN
-- data directly from the client (e.g. supabase-js) if you ever add a frontend.
--
-- Users are created in the dashboard (Authentication -> Users). There is no
-- public sign-up; login only.
-- =============================================================================

create extension if not exists pgcrypto;

-- -- Conversations -----------------------------------------------------------
create table if not exists public.conversations (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid references auth.users (id) on delete cascade,
    title       text,
    created_at  timestamptz not null default now()
);
create index if not exists idx_conversations_user on public.conversations (user_id, created_at desc);

-- -- Messages ----------------------------------------------------------------
create table if not exists public.messages (
    id               uuid primary key default gen_random_uuid(),
    conversation_id  uuid not null references public.conversations (id) on delete cascade,
    role             text not null check (role in ('user', 'assistant')),
    content          text not null,
    sources          jsonb,
    created_at       timestamptz not null default now()
);
create index if not exists idx_messages_conversation on public.messages (conversation_id, created_at);

-- -- Feedback (thumbs up/down + corrections) ---------------------------------
create table if not exists public.feedback (
    id          uuid primary key default gen_random_uuid(),
    message_id  uuid not null references public.messages (id) on delete cascade,
    user_id     uuid references auth.users (id) on delete set null,
    rating      text not null check (rating in ('up', 'down')),
    correction  text,
    created_at  timestamptz not null default now()
);
create index if not exists idx_feedback_message on public.feedback (message_id);

-- -- Query logs (analytics) --------------------------------------------------
create table if not exists public.query_logs (
    id                  uuid primary key default gen_random_uuid(),
    user_id             uuid references auth.users (id) on delete set null,
    conversation_id     uuid references public.conversations (id) on delete set null,
    question            text not null,
    answered            boolean not null default false,
    chunks_used         integer not null default 0,
    total_chunks_found  integer not null default 0,
    top_score           real not null default 0,
    space_key           text,
    created_at          timestamptz not null default now()
);
create index if not exists idx_query_logs_created  on public.query_logs (created_at desc);
create index if not exists idx_query_logs_answered on public.query_logs (answered);

-- =============================================================================
-- Row Level Security
-- The service-role backend bypasses these; they only matter for direct client
-- access. Each authenticated user can see their own rows.
-- =============================================================================
alter table public.conversations enable row level security;
alter table public.messages      enable row level security;
alter table public.feedback       enable row level security;
alter table public.query_logs     enable row level security;

drop policy if exists conv_owner on public.conversations;
create policy conv_owner on public.conversations
    for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

drop policy if exists msg_owner on public.messages;
create policy msg_owner on public.messages
    for all using (
        exists (
            select 1 from public.conversations c
            where c.id = messages.conversation_id and c.user_id = auth.uid()
        )
    );

drop policy if exists fb_owner on public.feedback;
create policy fb_owner on public.feedback
    for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- query_logs are write-by-backend / read-by-owner.
drop policy if exists ql_owner on public.query_logs;
create policy ql_owner on public.query_logs
    for select using (auth.uid() = user_id);
