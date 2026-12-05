ALTER TABLE community_drafts ADD COLUMN IF NOT EXISTS photo_file_id text;
UPDATE community_drafts
SET body=replace(body,
    'Победитель может забрать кофе или выпить его с Кириллом и поболтать до 30 минут.',
    'Победитель получает бесплатный кофе в Вышке.')
WHERE published_at IS NULL AND rejected_at IS NULL
  AND strpos(body, 'Победитель может забрать кофе или выпить его с Кириллом и поболтать до 30 минут.')>0;
