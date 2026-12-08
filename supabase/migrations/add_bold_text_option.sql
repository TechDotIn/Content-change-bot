-- Add bold_text toggle option to user_settings (idempotent migration)
ALTER TABLE public.user_settings
ADD COLUMN IF NOT EXISTS bold_text BOOLEAN DEFAULT false;
