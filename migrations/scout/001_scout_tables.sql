-- Scout tables (SKILLS-133086). Spec: docs/superpowers/specs/2026-12-10-scout-design.md §6.3.
-- Later tasks rely on these exact column names.

create table runs (
    run_id       serial primary key,
    as_of        date not null,                       -- the date the run treats as "today"
    mode         text not null check (mode in ('live', 'backtest', 'backfill')),
    started_at   timestamptz default now(),
    finished_at  timestamptz,
    sources_done text[] default '{}'
);

-- No author usernames are stored; author_hash is a salted hash.
create table raw_items (
    item_id     bigserial primary key,
    source      text not null,
    external_id text not null,
    url         text,
    url_norm    text,
    title       text,
    text        text,                                 -- short excerpt
    created_at  timestamptz not null,
    metrics     jsonb default '{}',
    author_hash text,
    fetched_at  timestamptz default now(),
    run_id      int references runs,
    unique (source, external_id)
);
create unique index raw_items_url_norm_key on raw_items (url_norm) where url_norm is not null;

create table item_activity (
    item_id  bigint references raw_items,
    day      date,
    comments int,
    primary key (item_id, day)
);

create table topics (
    topic_id            serial primary key,
    name                text not null,
    canonical_name      text unique not null,
    aliases             text[] default '{}',
    kind                text check (kind in ('course', 'security')),
    topic_type          text check (topic_type in
                            ('framework_tool', 'technique', 'model_release', 'concept', 'news')),
    description         text,
    first_seen          date not null,
    prior_year_mentions int
);

-- An item belongs to one topic; items with tech=false are recorded with topic_id null.
create table item_topics (
    item_id  bigint references raw_items,
    topic_id int references topics,
    primary key (item_id)
);

create table topic_signals (
    topic_id int,
    day      date,
    source   text,
    mentions int,
    authors  int,
    primary key (topic_id, day, source)
);

create table topic_scores (
    run_id    int,
    topic_id  int,
    as_of     date,
    priority  real,
    n         real,
    u         real,
    r         real,
    t         real,
    coverage  text,
    stage     text,
    labels    text[],
    breakdown jsonb,
    primary key (run_id, topic_id)
);

create table briefs (
    brief_id   serial primary key,
    topic_id   int,
    run_id     int,
    kind       text check (kind in ('brief', 'deep_dive')),
    body       jsonb,
    prompt     text,                                  -- prompt file stem
    created_at timestamptz default now()
);

create table sends (
    send_id          serial primary key,
    run_id           int,
    topic_id         int,
    advisory_id      text,
    brief_id         int,
    channel          text,
    slack_ts         text,
    score_at_send    real,
    mentions_at_send int,
    sent_at          timestamptz default now(),
    status           text default 'pending',
    decided_at       timestamptz,
    decided_by       text,                            -- Slack user ID only
    unique (run_id, topic_id),
    unique (run_id, advisory_id)
);

create table decisions (
    send_id    int references sends,
    action     text,
    slack_user text,                                  -- Slack user ID only
    at         timestamptz default now()
);
