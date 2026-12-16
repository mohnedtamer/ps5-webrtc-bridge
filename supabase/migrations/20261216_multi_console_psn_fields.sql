-- Migration: add per-console PSN device & pairing fields for multi-console streaming
-- Safe to run multiple times (idempotent).

alter table if exists public.console_psn_tokens
  add column if not exists device_uid text,
  add column if not exists psn_device_name text,
  add column if not exists regist_key text,
  add column if not exists morning text,
  add column if not exists updated_at timestamptz not null default now();

alter table if exists public.consoles
  add column if not exists device_uid text,
  add column if not exists psn_device_name text;
