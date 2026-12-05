ALTER TABLE product_feedback DROP CONSTRAINT IF EXISTS product_feedback_kind_check;
ALTER TABLE product_feedback ADD CONSTRAINT product_feedback_kind_check
    CHECK (kind IN ('bug', 'idea', 'kirill', 'team'));
