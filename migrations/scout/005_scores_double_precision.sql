-- SKILLS-133089 Scores were float4 (`real`), whose smallest value is about 1.4e-45. Newness is
-- exp(-prior_year/50) (spec §6.5), so a perennial topic with thousands of prior-year mentions
-- scores far below that and Postgres rejected the insert ("value out of range: underflow").
-- Tiny scores are correct, so store them as float8 rather than clamping them to zero.
alter table topic_scores
    alter column priority type double precision,
    alter column n        type double precision,
    alter column u        type double precision,
    alter column r        type double precision,
    alter column t        type double precision;

alter table sends alter column score_at_send type double precision;
