-- Generation settings for reproducible results 
ALTER TABLE bert_statistics
    ADD COLUMN IF NOT EXISTS seed integer,
    ADD COLUMN IF NOT EXISTS do_sample boolean,
    ADD COLUMN IF NOT EXISTS temperature real,
    ADD COLUMN IF NOT EXISTS max_new_tokens integer;
