-- ==============================================================================
-- AutoFlow Database Schema Migration (Supabase PostgreSQL)
-- Version: 1.5.0
-- Migration: 007_run_evaluations.sql
-- Description: Creates public.run_evaluations for asynchronous post-turn LLM
--              evaluation (faithfulness, RAG context relevance & precision,
--              and citation accuracy).
-- ==============================================================================

CREATE TABLE IF NOT EXISTS public.run_evaluations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID NOT NULL UNIQUE REFERENCES public.runs(id) ON DELETE CASCADE,
    trace_id VARCHAR(128),
    status VARCHAR(30) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed', 'skipped', 'failed')),
    faithfulness_score DOUBLE PRECISION,
    rag_context_relevance_score DOUBLE PRECISION,
    rag_context_precision_score DOUBLE PRECISION,
    citation_accuracy_score DOUBLE PRECISION,
    hallucination_detected BOOLEAN NOT NULL DEFAULT false,
    unsupported_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    citation_mismatches JSONB NOT NULL DEFAULT '[]'::jsonb,
    chunk_relevance_breakdown JSONB NOT NULL DEFAULT '[]'::jsonb,
    tools_audited JSONB NOT NULL DEFAULT '[]'::jsonb,
    critique TEXT DEFAULT '',
    judge_model VARCHAR(100) DEFAULT '',
    eval_latency_ms INTEGER,
    langfuse_synced BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_run_evaluations_run_id ON public.run_evaluations(run_id);
CREATE INDEX IF NOT EXISTS idx_run_evaluations_trace_id ON public.run_evaluations(trace_id);
CREATE INDEX IF NOT EXISTS idx_run_evaluations_status ON public.run_evaluations(status);
CREATE INDEX IF NOT EXISTS idx_run_evaluations_hallucination ON public.run_evaluations(hallucination_detected);

ALTER TABLE public.run_evaluations ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'Users can read evaluations for their runs') THEN
        CREATE POLICY "Users can read evaluations for their runs"
        ON public.run_evaluations FOR SELECT TO authenticated
        USING (
            EXISTS (
                SELECT 1 FROM public.runs r
                JOIN public.conversations c ON c.id = r.conversation_id
                WHERE r.id = run_evaluations.run_id AND c.user_id = auth.uid()
            )
        );
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'Allow service role full access to run_evaluations') THEN
        CREATE POLICY "Allow service role full access to run_evaluations"
        ON public.run_evaluations FOR ALL TO service_role
        USING (true) WITH CHECK (true);
    END IF;
END $$;
