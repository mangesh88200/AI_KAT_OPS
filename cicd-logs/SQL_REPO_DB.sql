BEGIN;


CREATE TABLE IF NOT EXISTS public.tbl_config
(
    id serial NOT NULL,
    katapult_module_id integer NOT NULL,
    module_name character varying(255) COLLATE pg_catalog."default" NOT NULL,
    technology character varying(100) COLLATE pg_catalog."default",
    development_branch character varying(255) COLLATE pg_catalog."default",
    repo_url text COLLATE pg_catalog."default",
    tbl_project_id integer NOT NULL,
    gitlab_project_id integer,
    created_on timestamp without time zone DEFAULT now(),
    updated_on timestamp without time zone DEFAULT now(),
    CONSTRAINT tbl_config_pkey PRIMARY KEY (id),
    CONSTRAINT tbl_config_katapult_module_id_key UNIQUE (katapult_module_id)
);

CREATE TABLE IF NOT EXISTS public.tbl_jobsummaries
(
    id serial NOT NULL,
    "time" timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    tbl_pipeline_id integer NOT NULL,
    job_id integer NOT NULL,
    project_id integer,
    job_name text COLLATE pg_catalog."default",
    job_url text COLLATE pg_catalog."default",
    error_summary text COLLATE pg_catalog."default",
    classification text COLLATE pg_catalog."default",
    ai_solution text COLLATE pg_catalog."default",
    manual_solution text COLLATE pg_catalog."default",
    job_status text COLLATE pg_catalog."default",
    retriggered integer DEFAULT 0,
    katapult_module_id integer,
    ticket_id integer,
    ticket_url text COLLATE pg_catalog."default",
    ticket_subject text COLLATE pg_catalog."default",
    ticket_description text COLLATE pg_catalog."default",
    ticket_priority text COLLATE pg_catalog."default",
    CONSTRAINT tbl_jobsummaries_pkey PRIMARY KEY (id),
    CONSTRAINT jobsummaries_unique_pipeline_job UNIQUE (tbl_pipeline_id, job_id)
);

CREATE TABLE IF NOT EXISTS public.tbl_pipelinesummaries
(
    id serial NOT NULL,
    "time" timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    pipeline_id integer NOT NULL,
    pipeline_url text COLLATE pg_catalog."default",
    pipeline_status text COLLATE pg_catalog."default",
    retriggered integer DEFAULT 0,
    tbl_config_id integer,
    branch text COLLATE pg_catalog."default",
    CONSTRAINT tbl_pipelinesummaries_pkey PRIMARY KEY (id),
    CONSTRAINT tbl_pipelinesummaries_pipeline_id_key UNIQUE (pipeline_id)
);

CREATE TABLE IF NOT EXISTS public.tbl_projects
(
    id serial NOT NULL,
    or_code character varying(100) COLLATE pg_catalog."default" NOT NULL,
    created_on timestamp without time zone DEFAULT now(),
    updated_on timestamp without time zone DEFAULT now(),
    CONSTRAINT tbl_projects_pkey PRIMARY KEY (id),
    CONSTRAINT tbl_projects_or_code_key UNIQUE (or_code)
);

ALTER TABLE IF EXISTS public.tbl_config
    ADD CONSTRAINT tbl_config_project_id_fkey FOREIGN KEY (tbl_project_id)
    REFERENCES public.tbl_projects (id) MATCH SIMPLE
    ON UPDATE NO ACTION
    ON DELETE NO ACTION;


ALTER TABLE IF EXISTS public.tbl_jobsummaries
    ADD CONSTRAINT tbl_jobsummaries_tbl_pipeline_id_fkey FOREIGN KEY (tbl_pipeline_id)
    REFERENCES public.tbl_pipelinesummaries (id) MATCH SIMPLE
    ON UPDATE NO ACTION
    ON DELETE NO ACTION;


ALTER TABLE IF EXISTS public.tbl_pipelinesummaries
    ADD CONSTRAINT tbl_pipelinesummaries_tbl_config_id_fkey FOREIGN KEY (tbl_config_id)
    REFERENCES public.tbl_config (id) MATCH SIMPLE
    ON UPDATE NO ACTION
    ON DELETE NO ACTION;

END;