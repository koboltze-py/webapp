-- Einmalig im SQL Editor des bestehenden Supabase-Projekts ausführen.
--
-- Ergänzt sick_reports.mitarbeiter_id - Verknüpfung zu den Personal-
-- Stammdaten, analog zu dienstplan.mitarbeiter_id (siehe
-- mitarbeiter_historie_und_benutzer_aktivitaet.sql). Wird vom Backend beim
-- Anlegen/Bearbeiten einer Krankmeldung automatisch aufgelöst (siehe
-- backend\app\repository.py: SupabaseReportsRepository._resolve_mitarbeiter_id)
-- und bleibt NULL, wenn der eingetragene Name keinem (eindeutigen)
-- Stammdatensatz entspricht.
--
-- Grundlage für die Erkennung überschneidender Krankmeldungen derselben
-- Person (siehe backend\app\repository.py: find_overlapping), die zuvor nur
-- über den freien Textvergleich der Spalte `employee` möglich war und
-- dadurch mehrfach angelegte Krankmeldungen für dieselbe Person nicht
-- zuverlässig erkannt hat.

alter table public.sick_reports
  add column if not exists mitarbeiter_id bigint;

create index if not exists sick_reports_mitarbeiter_id_idx on public.sick_reports(mitarbeiter_id);
