-- ==============================================================================
-- AutoFlow Database Schema Migration (Supabase PostgreSQL)
-- Version: 1.6.0
-- Migration: 008_conversation_memory_facts.sql
-- Description: Adds persistent rolling summary and structured key-value JSON
--              memory facts (`memory_facts`) to `public.conversations` so
--              important facts remain attached irrespective of the 5,000-token
--              history compaction threshold.
-- ==============================================================================

ALTER TABLE public.conversations
    ADD COLUMN IF NOT EXISTS memory_summary TEXT DEFAULT '',
    ADD COLUMN IF NOT EXISTS memory_facts JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS summarized_message_count INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_conversations_memory_facts
    ON public.conversations USING GIN (memory_facts);
