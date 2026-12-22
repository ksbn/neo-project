CREATE TABLE public.anomaly_alerts (
    neo_reference_id text NOT NULL,
    close_approach_date date NOT NULL,
    rule text NOT NULL,
    severity smallint NOT NULL,
    message text NOT NULL,
    value double precision,
    threshold double precision,
    raised_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT chk_anomaly_alerts_severity CHECK (((severity >= 1) AND (severity <= 4)))
);

CREATE TABLE public.asteroids (
    neo_reference_id text NOT NULL,
    name text NOT NULL,
    nasa_jpl_url text,
    absolute_magnitude_h numeric(6,3),
    estimated_diameter_min_km numeric(14,6),
    estimated_diameter_max_km numeric(14,6),
    is_potentially_hazardous boolean DEFAULT false NOT NULL,
    is_sentry_object boolean DEFAULT false NOT NULL,
    close_approach_date date,
    relative_velocity_km_s numeric(14,6),
    miss_distance_km numeric(20,3),
    orbiting_body text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT chk_diameter_range CHECK (((estimated_diameter_min_km IS NULL) OR (estimated_diameter_max_km IS NULL) OR (estimated_diameter_min_km <= estimated_diameter_max_km)))
);

CREATE TABLE public.close_approaches (
    neo_reference_id text NOT NULL,
    close_approach_date date NOT NULL,
    orbiting_body text NOT NULL,
    relative_velocity_km_s numeric(14,6) NOT NULL,
    miss_distance_km numeric(20,3) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.idempotency_keys (
    scope text NOT NULL,
    key text NOT NULL,
    request_hash text NOT NULL,
    status_code smallint NOT NULL,
    response_body jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL
);

CREATE TABLE public.ingestion_runs (
    id bigint NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone NOT NULL,
    start_date date NOT NULL,
    end_date date NOT NULL,
    status text NOT NULL,
    windows_total integer NOT NULL,
    windows_done integer NOT NULL,
    fetched integer NOT NULL,
    inserted integer NOT NULL,
    updated integer NOT NULL,
    unchanged integer NOT NULL,
    invalid integer NOT NULL,
    missing_dates integer NOT NULL,
    new_approaches integer NOT NULL,
    error_category text,
    error_message text,
    CONSTRAINT chk_ingestion_runs_dates CHECK ((start_date <= end_date)),
    CONSTRAINT chk_ingestion_runs_error CHECK (((status = 'success'::text) = (error_category IS NULL))),
    CONSTRAINT chk_ingestion_runs_status CHECK ((status = ANY (ARRAY['success'::text, 'partial'::text, 'failed'::text])))
);

ALTER TABLE public.ingestion_runs ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.ingestion_runs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.mcp_oauth_clients (
    client_id text NOT NULL,
    info jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.mcp_oauth_grants (
    token_sha256 text NOT NULL,
    kind text NOT NULL,
    client_id text NOT NULL,
    data jsonb NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT chk_mcp_oauth_grants_kind CHECK ((kind = ANY (ARRAY['code'::text, 'refresh'::text])))
);

CREATE TABLE public.orbit_approaches (
    neo_reference_id text NOT NULL,
    close_approach_date date NOT NULL,
    relative_velocity_km_s double precision NOT NULL,
    miss_distance_km double precision NOT NULL,
    CONSTRAINT orbit_approaches_miss_distance_km_check CHECK ((miss_distance_km >= (0)::double precision)),
    CONSTRAINT orbit_approaches_relative_velocity_km_s_check CHECK ((relative_velocity_km_s >= (0)::double precision))
);

CREATE TABLE public.orbital_elements (
    neo_reference_id text NOT NULL,
    semi_major_axis_au double precision NOT NULL,
    eccentricity double precision NOT NULL,
    inclination_deg double precision NOT NULL,
    ascending_node_deg double precision NOT NULL,
    perihelion_argument_deg double precision NOT NULL,
    mean_anomaly_deg double precision NOT NULL,
    epoch_jd double precision NOT NULL,
    orbit_id text,
    orbit_class text,
    moid_au double precision,
    fetched_at timestamp with time zone NOT NULL,
    approaches_known boolean DEFAULT false NOT NULL,
    CONSTRAINT chk_orbital_elements_ellipse CHECK (((semi_major_axis_au > (0)::double precision) AND (eccentricity >= (0)::double precision) AND (eccentricity < (1)::double precision)))
);

CREATE TABLE public.schema_migrations (
    version character varying NOT NULL
);

CREATE TABLE public.users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    email text NOT NULL,
    google_sub text,
    role text DEFAULT 'user'::text NOT NULL,
    active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_sign_in_at timestamp with time zone,
    email_key text GENERATED ALWAYS AS (
CASE
    WHEN (split_part(email, '@'::text, 2) = ANY (ARRAY['gmail.com'::text, 'googlemail.com'::text])) THEN (replace(split_part(email, '@'::text, 1), '.'::text, ''::text) || '@gmail.com'::text)
    ELSE email
END) STORED,
    signed_up_at timestamp with time zone,
    CONSTRAINT chk_users_email CHECK (((email = lower(email)) AND ((char_length(email) >= 3) AND (char_length(email) <= 254)) AND (POSITION(('@'::text) IN (email)) > 1))),
    CONSTRAINT chk_users_role CHECK ((role = ANY (ARRAY['admin'::text, 'user'::text])))
);

CREATE TABLE public.watchlist (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    neo_reference_id text NOT NULL,
    priority text NOT NULL,
    alert_threshold_ld double precision,
    note text,
    tags text[] DEFAULT '{}'::text[] NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    proposal_id uuid,
    user_id uuid,
    CONSTRAINT chk_watchlist_note CHECK (((note IS NULL) OR (char_length(note) <= 500))),
    CONSTRAINT chk_watchlist_priority CHECK ((priority = ANY (ARRAY['low'::text, 'medium'::text, 'high'::text, 'critical'::text]))),
    CONSTRAINT chk_watchlist_tags CHECK ((cardinality(tags) <= 5)),
    CONSTRAINT chk_watchlist_threshold CHECK (((alert_threshold_ld IS NULL) OR ((alert_threshold_ld > (0)::double precision) AND (alert_threshold_ld <= (100)::double precision))))
);

CREATE TABLE public.watchlist_proposals (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    neo_reference_id text NOT NULL,
    basis_date date NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    reason text NOT NULL,
    metrics_snapshot jsonb NOT NULL,
    source text NOT NULL,
    provider text,
    model text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    decided_at timestamp with time zone,
    suggested_priority text,
    suggested_alert_threshold_ld double precision,
    trace jsonb DEFAULT '[]'::jsonb NOT NULL,
    kind text DEFAULT 'watch'::text NOT NULL,
    current_priority text,
    current_alert_threshold_ld double precision,
    user_id uuid,
    CONSTRAINT chk_watchlist_proposals_agent_suggests CHECK (((source = 'agent'::text) OR (kind = 'update'::text) OR ((suggested_priority IS NULL) AND (suggested_alert_threshold_ld IS NULL)))),
    CONSTRAINT chk_watchlist_proposals_current CHECK (((kind = 'update'::text) = (current_priority IS NOT NULL))),
    CONSTRAINT chk_watchlist_proposals_current_priority CHECK (((current_priority IS NULL) OR (current_priority = ANY (ARRAY['low'::text, 'medium'::text, 'high'::text, 'critical'::text])))),
    CONSTRAINT chk_watchlist_proposals_decided CHECK (((status = 'pending'::text) = (decided_at IS NULL))),
    CONSTRAINT chk_watchlist_proposals_kind CHECK ((kind = ANY (ARRAY['watch'::text, 'update'::text]))),
    CONSTRAINT chk_watchlist_proposals_llm CHECK (((source = ANY (ARRAY['agent'::text, 'llm'::text])) = ((provider IS NOT NULL) AND (model IS NOT NULL)))),
    CONSTRAINT chk_watchlist_proposals_reason CHECK (((char_length(reason) >= 1) AND (char_length(reason) <= 600))),
    CONSTRAINT chk_watchlist_proposals_source CHECK ((source = ANY (ARRAY['agent'::text, 'llm'::text, 'rules'::text]))),
    CONSTRAINT chk_watchlist_proposals_status CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'dismissed'::text]))),
    CONSTRAINT chk_watchlist_proposals_suggested_priority CHECK (((suggested_priority IS NULL) OR (suggested_priority = ANY (ARRAY['low'::text, 'medium'::text, 'high'::text, 'critical'::text])))),
    CONSTRAINT chk_watchlist_proposals_suggested_threshold CHECK (((suggested_alert_threshold_ld IS NULL) OR ((suggested_alert_threshold_ld > (0)::double precision) AND (suggested_alert_threshold_ld <= (100)::double precision)))),
    CONSTRAINT chk_watchlist_proposals_trace CHECK ((jsonb_typeof(trace) = 'array'::text))
);

ALTER TABLE ONLY public.anomaly_alerts
    ADD CONSTRAINT anomaly_alerts_pkey PRIMARY KEY (neo_reference_id, close_approach_date, rule);

ALTER TABLE ONLY public.asteroids
    ADD CONSTRAINT asteroids_pkey PRIMARY KEY (neo_reference_id);

ALTER TABLE ONLY public.close_approaches
    ADD CONSTRAINT close_approaches_pkey PRIMARY KEY (neo_reference_id, close_approach_date, orbiting_body);

ALTER TABLE ONLY public.idempotency_keys
    ADD CONSTRAINT idempotency_keys_pkey PRIMARY KEY (scope, key);

ALTER TABLE ONLY public.ingestion_runs
    ADD CONSTRAINT ingestion_runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.mcp_oauth_clients
    ADD CONSTRAINT mcp_oauth_clients_pkey PRIMARY KEY (client_id);

ALTER TABLE ONLY public.mcp_oauth_grants
    ADD CONSTRAINT mcp_oauth_grants_pkey PRIMARY KEY (token_sha256);

ALTER TABLE ONLY public.orbit_approaches
    ADD CONSTRAINT orbit_approaches_pkey PRIMARY KEY (neo_reference_id, close_approach_date);

ALTER TABLE ONLY public.orbital_elements
    ADD CONSTRAINT orbital_elements_pkey PRIMARY KEY (neo_reference_id);

ALTER TABLE ONLY public.schema_migrations
    ADD CONSTRAINT schema_migrations_pkey PRIMARY KEY (version);

ALTER TABLE ONLY public.watchlist_proposals
    ADD CONSTRAINT uq_watchlist_proposals_pass UNIQUE NULLS NOT DISTINCT (user_id, neo_reference_id, basis_date, kind);

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT uq_watchlist_user_object UNIQUE NULLS NOT DISTINCT (user_id, neo_reference_id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_google_sub_key UNIQUE (google_sub);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT watchlist_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT watchlist_proposal_id_key UNIQUE (proposal_id);

ALTER TABLE ONLY public.watchlist_proposals
    ADD CONSTRAINT watchlist_proposals_pkey PRIMARY KEY (id);

CREATE INDEX idx_anomaly_alerts_severity_date ON public.anomaly_alerts USING btree (severity DESC, close_approach_date DESC);

CREATE INDEX idx_asteroids_close_approach_date ON public.asteroids USING btree (close_approach_date);

CREATE INDEX idx_asteroids_hazardous ON public.asteroids USING btree (is_potentially_hazardous);

CREATE INDEX idx_close_approaches_date ON public.close_approaches USING btree (close_approach_date);

CREATE INDEX idx_idempotency_keys_expires_at ON public.idempotency_keys USING btree (expires_at);

CREATE INDEX idx_ingestion_runs_finished_at ON public.ingestion_runs USING btree (finished_at DESC);

CREATE INDEX idx_mcp_oauth_grants_client ON public.mcp_oauth_grants USING btree (client_id);

CREATE INDEX idx_orbit_approaches_date ON public.orbit_approaches USING btree (close_approach_date);

CREATE INDEX idx_watchlist_proposals_user_status_created ON public.watchlist_proposals USING btree (user_id, status, created_at DESC);

CREATE INDEX ix_users_signed_up_at ON public.users USING btree (signed_up_at) WHERE (signed_up_at IS NOT NULL);

CREATE UNIQUE INDEX uq_users_email_key ON public.users USING btree (email_key);

CREATE UNIQUE INDEX uq_watchlist_proposals_one_pending ON public.watchlist_proposals USING btree (user_id, neo_reference_id) NULLS NOT DISTINCT WHERE (status = 'pending'::text);

ALTER TABLE ONLY public.anomaly_alerts
    ADD CONSTRAINT anomaly_alerts_neo_reference_id_fkey FOREIGN KEY (neo_reference_id) REFERENCES public.asteroids(neo_reference_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.close_approaches
    ADD CONSTRAINT close_approaches_neo_reference_id_fkey FOREIGN KEY (neo_reference_id) REFERENCES public.asteroids(neo_reference_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.mcp_oauth_grants
    ADD CONSTRAINT mcp_oauth_grants_client_id_fkey FOREIGN KEY (client_id) REFERENCES public.mcp_oauth_clients(client_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.orbit_approaches
    ADD CONSTRAINT orbit_approaches_neo_reference_id_fkey FOREIGN KEY (neo_reference_id) REFERENCES public.orbital_elements(neo_reference_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT watchlist_neo_reference_id_fkey FOREIGN KEY (neo_reference_id) REFERENCES public.asteroids(neo_reference_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT watchlist_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.watchlist_proposals(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.watchlist_proposals
    ADD CONSTRAINT watchlist_proposals_neo_reference_id_fkey FOREIGN KEY (neo_reference_id) REFERENCES public.asteroids(neo_reference_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.watchlist_proposals
    ADD CONSTRAINT watchlist_proposals_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.watchlist
    ADD CONSTRAINT watchlist_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

