"""CRUD für Krankmeldungen. Jede Änderung wird im Änderungsprotokoll
(sick_report_audit) UND in der Mitarbeiter-Historie (siehe
mitarbeiter_historie.py) festgehalten. Nur die Rolle 'admin' darf den
Careman-Status setzen oder umschalten – Disponent und Schichtleitung können
ihn weder beim Anlegen noch beim Bearbeiten verändern (Server-seitig
erzwungen, analog zur bisherigen Supabase-Policy-Logik im Frontend).

Jede Anlage/Bearbeitung/Löschung gleicht außerdem automatisch den
Krank-Status bestehender Dienstplan-Einträge derselben Person ab (siehe
sync_dienstplan_krank_status in routers/dienstplan.py) - das Gegenstück zur
Krankmeldungs-Erstellung/-Löschung beim Setzen/Entfernen des Krank-Status IM
Dienstplan selbst (siehe DienstplanEintragUpdate.auch_krankmeldung_loeschen).
Die dabei geänderten Tage werden zurückgegeben, damit das Frontend eine
Info/Warnung dazu anzeigen kann (siehe ReportOut.dienstplan_sync_tage).

Die eigentliche Speicherung (lokale SQLite-Datenbank oder dauerhaft in
Supabase) übernimmt die Repository-Abstraktion in ../repository.py."""
from __future__ import annotations

from datetime import date
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..aktivitaet import record_activity
from ..deps import require_admin, require_disponent
from ..mitarbeiter_matching import ist_mitarbeiter_name_bekannt
from ..modules_repository import get_dienstplan_repository, get_mitarbeiter_repository
from ..repository import ReportsRepository, get_reports_repository
from ..schemas import CaremanUpdate, ReportCreate, ReportOut, ReportUpdate
from .dienstplan import sync_dienstplan_krank_status

router = APIRouter(prefix="/api/reports", tags=["reports"])


def _entity_id(obj) -> object:
    """ID eines Repository-Ergebnisses, egal ob ORM-Objekt (lokal) oder
    dict (Supabase-Zeile)."""
    return obj["id"] if isinstance(obj, dict) else obj.id


def _report_felder(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return {"id": row["id"], "employee": row["employee"], "sick_from": row["sick_from"], "sick_to": row["sick_to"]}
    return {"id": row.id, "employee": row.employee, "sick_from": row.sick_from, "sick_to": row.sick_to}


def _bestehende_report_felder(repo: ReportsRepository, report_id: str) -> Optional[dict[str, Any]]:
    """Name + Zeitraum einer Krankmeldung VOR einer Bearbeitung/Löschung -
    Grundlage für den Dienstplan-Abgleich (siehe
    sync_dienstplan_krank_status), da update_report/delete_report selbst
    keinen vorherigen Stand zurückgeben."""
    for row in repo.list_reports():
        felder = _report_felder(row)
        if str(felder["id"]) == str(report_id):
            return felder
    return None


def _dienstplan_sync_hinweis(request: Request, *, employee: str, tage: List[date], aktion: str) -> None:
    """Protokolliert einen automatischen Dienstplan-Abgleich (siehe
    sync_dienstplan_krank_status) im allgemeinen Änderungsprotokoll, damit er
    - genau wie die manuellen Dienstplan-Änderungen - nachvollziehbar bleibt."""
    if not tage:
        return
    record_activity(
        request, aktion="UPDATE", bereich="Dienstplan",
        entity_typ="dienstplan", entity_id=None, entity_bezeichnung=employee,
        beschreibung=(
            f"Krank-Status im Dienstplan für {len(tage)} Tag(e) automatisch {aktion} "
            f"(ausgelöst durch Krankmeldung von {employee})."
        ),
    )


def _pruefe_mitarbeiter_bekannt(employee: str, mitarbeiter_repo) -> None:
    """Erzwingt, dass als 'Meldender' nur eine Person aus den aktiven
    Mitarbeiter-Stammdaten eingetragen werden kann (siehe
    mitarbeiter_matching.ist_mitarbeiter_name_bekannt) - verhindert neue,
    nicht gepflegte Namen und hilft damit, die Stammdaten sauber zu halten."""
    if not ist_mitarbeiter_name_bekannt(employee, mitarbeiter_repo.list_mitarbeiter()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{employee}' ist kein aktiver Mitarbeiter-Stammdatensatz. "
            "Bitte aus den Mitarbeiter-Stammdaten auswählen (ggf. dort zuerst anlegen).",
        )


@router.get("", response_model=List[ReportOut])
def list_reports(
    repo: ReportsRepository = Depends(get_reports_repository),
    role: str = Depends(require_disponent),
):
    return repo.list_reports()


@router.post("", response_model=ReportOut, status_code=status.HTTP_201_CREATED)
def create_report(
    payload: ReportCreate,
    request: Request,
    repo: ReportsRepository = Depends(get_reports_repository),
    mitarbeiter_repo=Depends(get_mitarbeiter_repository),
    dienstplan_repo=Depends(get_dienstplan_repository),
    role: str = Depends(require_disponent),
):
    _pruefe_mitarbeiter_bekannt(payload.employee, mitarbeiter_repo)
    actor_username = request.session.get("username", role)
    report = repo.create_report(payload.model_dump(), role, actor_username)
    record_activity(
        request, aktion="CREATE", bereich="Krankmeldungen",
        entity_typ="sick_report", entity_id=_entity_id(report),
        entity_bezeichnung=payload.employee,
        beschreibung=f"Krankmeldung angelegt: {payload.employee} ({payload.sick_from} bis {payload.sick_to})",
    )
    # Gegenstück zu auch_krankmeldung_loeschen im Dienstplan: eine neue
    # Krankmeldung markiert bestehende Dienstplan-Einträge dieser Person im
    # gemeldeten Zeitraum automatisch als "Krank" (siehe
    # sync_dienstplan_krank_status) - die betroffenen Tage werden als
    # Info/Warnung zurückgegeben.
    geaenderte_tage = sync_dienstplan_krank_status(
        payload.employee, payload.sick_from, payload.sick_to, soll_krank=True,
        repo=dienstplan_repo, reports_repo=repo, role=role, actor_username=actor_username,
    )
    _dienstplan_sync_hinweis(request, employee=payload.employee, tage=geaenderte_tage, aktion="gesetzt")
    ergebnis = ReportOut.model_validate(report)
    ergebnis.dienstplan_sync_tage = geaenderte_tage
    return ergebnis


@router.put("/{report_id}", response_model=ReportOut)
def update_report(
    report_id: str,
    payload: ReportUpdate,
    request: Request,
    repo: ReportsRepository = Depends(get_reports_repository),
    mitarbeiter_repo=Depends(get_mitarbeiter_repository),
    dienstplan_repo=Depends(get_dienstplan_repository),
    role: str = Depends(require_disponent),
):
    _pruefe_mitarbeiter_bekannt(payload.employee, mitarbeiter_repo)
    actor_username = request.session.get("username", role)
    vorher = _bestehende_report_felder(repo, report_id)
    report = repo.update_report(report_id, payload.model_dump(), role, actor_username)
    record_activity(
        request, aktion="UPDATE", bereich="Krankmeldungen",
        entity_typ="sick_report", entity_id=report_id, entity_bezeichnung=payload.employee,
        beschreibung=f"Krankmeldung bearbeitet: {payload.employee}",
    )
    # Abgleich des Dienstplans mit dem NEUEN Stand: zuerst den alten
    # Zeitraum/Namen "freigeben" (außer ein anderer, weiterhin bestehender
    # Report deckt den Tag noch ab, siehe sync_dienstplan_krank_status),
    # danach den neuen Zeitraum/Namen setzen. Deckt sowohl eine reine
    # Zeitraum-Änderung als auch eine Korrektur des Namens ab.
    geaenderte_tage: List[date] = []
    if vorher:
        geaenderte_tage += sync_dienstplan_krank_status(
            vorher["employee"], vorher["sick_from"], vorher["sick_to"], soll_krank=False,
            repo=dienstplan_repo, reports_repo=repo, role=role, actor_username=actor_username,
        )
    geaenderte_tage += sync_dienstplan_krank_status(
        payload.employee, payload.sick_from, payload.sick_to, soll_krank=True,
        repo=dienstplan_repo, reports_repo=repo, role=role, actor_username=actor_username,
    )
    geaenderte_tage = sorted(set(geaenderte_tage))
    _dienstplan_sync_hinweis(request, employee=payload.employee, tage=geaenderte_tage, aktion="angepasst")
    ergebnis = ReportOut.model_validate(report)
    ergebnis.dienstplan_sync_tage = geaenderte_tage
    return ergebnis


@router.patch("/{report_id}/careman", response_model=ReportOut)
def toggle_careman(
    report_id: str,
    payload: CaremanUpdate,
    request: Request,
    repo: ReportsRepository = Depends(get_reports_repository),
    role: str = Depends(require_admin),
):
    report = repo.toggle_careman(report_id, payload.careman_done, role)
    record_activity(
        request, aktion="UPDATE", bereich="Krankmeldungen",
        entity_typ="sick_report", entity_id=report_id,
        beschreibung=f"Careman-Status gesetzt auf {'erledigt' if payload.careman_done else 'offen'}",
    )
    return report


@router.delete("/{report_id}")
def delete_report(
    report_id: str,
    request: Request,
    repo: ReportsRepository = Depends(get_reports_repository),
    dienstplan_repo=Depends(get_dienstplan_repository),
    role: str = Depends(require_disponent),
):
    actor_username = request.session.get("username", role)
    vorher = _bestehende_report_felder(repo, report_id)
    repo.delete_report(report_id, role, actor_username)
    record_activity(
        request, aktion="DELETE", bereich="Krankmeldungen",
        entity_typ="sick_report", entity_id=report_id,
        beschreibung="Krankmeldung gelöscht.",
    )
    # Gegenstück zum Entfernen des Krank-Status IM Dienstplan (siehe
    # auch_krankmeldung_loeschen): eine gelöschte Krankmeldung entfernt den
    # Krank-Status bestehender Dienstplan-Einträge dieser Person im
    # (ehemals) gemeldeten Zeitraum wieder - außer ein anderer, weiterhin
    # bestehender Report deckt den Tag noch ab (siehe
    # sync_dienstplan_krank_status). Die betroffenen Tage kommen als
    # Info/Warnung in der Antwort zurück.
    geaenderte_tage: List[date] = []
    if vorher:
        geaenderte_tage = sync_dienstplan_krank_status(
            vorher["employee"], vorher["sick_from"], vorher["sick_to"], soll_krank=False,
            repo=dienstplan_repo, reports_repo=repo, role=role, actor_username=actor_username,
        )
        _dienstplan_sync_hinweis(request, employee=vorher["employee"], tage=geaenderte_tage, aktion="entfernt")
    return {"ok": True, "dienstplan_sync_tage": geaenderte_tage}
