from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Callable

from cargos_downloader.api import DownloadCancelled, SgdApiClient, SgdApiError
from cargos_downloader.batch_download import download_pending
from cargos_downloader.request_context import ListingContext, parse_bool
from cargos_downloader.classification import (
    EXTERNAL_ORIGINS,
    ORIGIN_PERSONAL,
    classify_document,
    registrant_label,
)
from cargos_downloader.storage import (
    context_matches,
    database_path,
    file_download_entries,
    file_download_sources,
    file_catalog_session,
    verified_file_sizes,
    init_database,
    mark_file_download,
    registrant_names,
    rename_file_download,
    upsert_related_records,
    upsert_documents,
    upsert_file_download_tasks,
    write_context,
    read_context,
)


INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
SPACES = re.compile(r"\s+")
EXTERNAL_FILES_DIR = "_EXTERNOS"
PERSONAL_FILES_DIR = "_PERSONALES"
UNKNOWN_REGISTRANT_DIR = "SIN USUARIO"
NO_NUMBER_RANGE = "SIN NUMERO"
MIN_RECORD_PERIOD = 2015
MIN_FILE_PERIOD = 2023


@dataclass(frozen=True)
class DownloadOptions:
    service_url: str
    token: str
    output_dir: Path
    scope: str
    depe_id: int
    period: int
    per_page: int
    group_size: int
    include_related: bool
    include_personal_for_office: bool
    related_batch_size: int = 200
    identity: str = ""

    def __post_init__(self):
        object.__setattr__(self, "include_personal_for_office", parse_bool(self.include_personal_for_office))
        object.__setattr__(self, "include_related", parse_bool(self.include_related))

    @property
    def context(self):
        return ListingContext(self.service_url, self.identity, self.period, self.scope, self.depe_id,
                              self.scope == "oficina" and self.include_personal_for_office,
                              self.include_related)


@dataclass
class DownloadStats:
    documents: int = 0
    documents_excluded: int = 0
    related_documents: int = 0
    records_processed: int = 0
    records_total: int = 0
    related_missing_master_id: int = 0
    related_mismatched_relation: int = 0
    related_with_files_arrays: int = 0
    files_downloaded: int = 0
    files_skipped: int = 0
    files_failed: int = 0
    database_file: Path | None = None


@dataclass
class FileDownloadStats:
    files_total: int = 0
    files_downloaded: int = 0
    files_skipped: int = 0
    files_failed: int = 0
    files_moved: int = 0
    catalog_file: Path | None = None
    cancelled: bool = False
    files_verified: int = 0
    files_excluded: int = 0


def sanitize_filename(value: object, fallback: str = "sin_nombre") -> str:
    text = str(value or "").strip()
    text = INVALID_FILENAME.sub("_", text)
    text = SPACES.sub(" ", text).strip(" ._")
    return text[:160] or fallback


def document_name(document: dict, *, disambiguate: bool = False) -> str:
    """Nombre de carpeta del documento.

    Con `disambiguate`, un documento sin siglas agrega su Reg. SGD para que
    dos externos de entidades distintas con el mismo numero no compartan carpeta.
    """
    tipo = sanitize_filename(document.get("tdoc_descripcion"), "DOCUMENTO")
    number = document.get("docu_numero_doc")
    siglas = sanitize_filename(document.get("docu_siglas_doc"), "")
    if number is None:
        number_text = document.get("iddocumento_text") or document.get("iddocumento")
    else:
        try:
            number_text = str(int(number)).zfill(6)
        except (TypeError, ValueError):
            number_text = str(number).strip()
    parts = [tipo, str(number_text)]
    if siglas:
        parts.append(siglas)
    elif disambiguate and document.get("iddocumento") is not None:
        parts.append(f"[Reg {document.get('iddocumento')}]")
    return sanitize_filename(" ".join(parts), str(document.get("iddocumento", "documento")))


def range_name(document: dict, group_size: int) -> str:
    value = document.get("docu_numero_doc") or document.get("iddocumento") or 1
    try:
        number = int(value)
    except (TypeError, ValueError):
        return NO_NUMBER_RANGE
    group_size = max(1, group_size)
    start = ((max(1, number) - 1) // group_size) * group_size + 1
    end = start + group_size - 1
    return f"{start:06d}-{end:06d}"


def document_folder(
    base_dir: Path,
    document: dict,
    group_size: int,
    *,
    disambiguate: bool = False,
) -> Path:
    tipo = sanitize_filename(document.get("tdoc_descripcion"), "DOCUMENTO")
    return (
        base_dir
        / tipo
        / range_name(document, group_size)
        / document_name(document, disambiguate=disambiguate)
    )


def owner_folder(output_dir: Path, master_document: dict, names: dict[str, str]) -> tuple[Path, bool]:
    """Carpeta base segun el origen del principal: oficina, personal o externo.

    Devuelve tambien si el documento es externo, para desambiguar sus nombres.
    """
    classification = classify_document(master_document)
    if classification.group in EXTERNAL_ORIGINS:
        return output_dir / EXTERNAL_FILES_DIR / _registrant_folder(classification.registrant_id, names), True
    if classification.group == ORIGIN_PERSONAL:
        return output_dir / PERSONAL_FILES_DIR / _registrant_folder(classification.registrant_id, names), False
    return output_dir, False


def _registrant_folder(registrant_id: str | None, names: dict[str, str]) -> str:
    return sanitize_filename(registrant_label(registrant_id, names), UNKNOWN_REGISTRANT_DIR)


def file_name(file_data: dict, prefix: str | None = None) -> str:
    name = sanitize_filename(file_data.get("file_name"), f"archivo_{file_data.get('id')}")
    if "." not in Path(name).name and file_data.get("file_tipo") == "application/pdf":
        name += ".pdf"
    if prefix:
        name = f"{sanitize_filename(prefix)}_{name}"
    return name


def expected_size(file_data: dict) -> int | None:
    raw = file_data.get("file_size")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def should_skip(destination: Path, file_data: dict) -> bool:
    try:
        actual_size = destination.stat().st_size
    except FileNotFoundError:
        return False
    size = expected_size(file_data)
    return size is None or actual_size == size


def _allowed_principal(document, options, log):
    if (options.scope == "oficina" and not options.context.include_personal
            and str(document.get("docu_tipo")).strip() == "1"):
        log(f"AVISO: principal apartado antes de descargar: Reg. SGD: {_document_identifier(document)}; "
            "docu_tipo=1 con include_personal=false. Renueve Descargar registros.")
        return False
    return True


def run_download(
    options: DownloadOptions,
    log: Callable[[str], None],
    stopped: Callable[[], bool] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> DownloadStats:
    if options.period < MIN_RECORD_PERIOD:
        raise SgdApiError(f"Los registros solo estan disponibles desde el periodo {MIN_RECORD_PERIOD}.")
    log("Preparando base local...")
    previous = read_context(options.output_dir)
    current = options.context.metadata()
    if any(previous.get(key) and previous[key] != current[key] for key in ("server_key", "identity_key")):
        raise SgdApiError("El destino local pertenece a otro servidor o identidad. "
                          "Seleccione otra carpeta destino para no reutilizar sus adjuntos.")
    client = SgdApiClient(options.service_url, token=options.token, timeout=120)
    stats = DownloadStats()
    db_path = database_path(options.output_dir)
    init_database(db_path)
    stats.database_file = db_path
    page = 1
    fecha_desde = f"{options.period}-01-01"
    fecha_hasta = f"{options.period}-12-31"
    master_documents: dict[int, dict[str, Any]] = {}

    log(f"Consultando documentos: scope={options.scope}, depe_id={options.depe_id}, periodo={options.period}.")
    while True:
        if stopped and stopped():
            log("Descarga cancelada por el usuario.")
            break

        log(f"Solicitando pagina {page}...")
        response = client.documents(
            scope=options.scope,
            depe_id=options.depe_id,
            page=page,
            per_page=options.per_page,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            include_files=True,
            include_personal=(
                options.scope == "oficina" and options.include_personal_for_office
            ),
            with_total=page == 1,
        )
        if page == 1:
            stats.records_total = _response_total(response)
            if progress and stats.records_total:
                progress(stats.records_processed, stats.records_total, "Consultando documentos principales")
        if stopped and stopped():
            break
        if page == 1:
            # Replace only after the first successful response, never on a failed request.
            write_context(options.output_dir, period=options.period, scope=options.scope,
                          depe_id=options.depe_id, snapshot=options.context.metadata(), reset_selection=True)
            log("Renovando seleccion documental local; se conservan los adjuntos descargados.")
        documents = response.get("data", [])
        if not documents:
            break

        if stopped and stopped():
            break

        received_count = len(documents)
        documents = [document for document in documents if _allowed_principal(document, options, log)]
        stats.documents_excluded += received_count - len(documents)
        saved = upsert_documents(
            db_path,
            documents,
            period=options.period,
            scope=options.scope,
            depe_id=options.depe_id,
        )
        stats.documents += saved
        stats.records_processed += received_count
        log(f"Pagina {page}: {saved} documentos principales registrados.")
        if progress:
            progress(stats.records_processed, stats.records_total, "Documentos principales")

        for document in documents:
            master_id = int(document["iddocumento"])
            master_documents[master_id] = document

        meta = response.get("meta", {})
        if not meta.get("has_more_pages"):
            break
        page += 1

    if options.include_related and master_documents:
        _sync_related_batches(
            client,
            options,
            db_path,
            list(master_documents),
            log,
            stats,
            stopped,
            progress,
        )

    log(f"Base local actualizada: {db_path}")
    return stats


def _sync_related_batches(
    client: SgdApiClient,
    options: DownloadOptions,
    db_path: Path,
    master_ids: list[int],
    log: Callable[[str], None],
    stats: DownloadStats,
    stopped: Callable[[], bool] | None,
    progress: Callable[[int, int, str], None] | None,
) -> None:
    master_batch_size = max(1, options.related_batch_size)
    related_page_size = max(1, options.per_page)
    for batch_number, document_ids in enumerate(_chunks(master_ids, master_batch_size), start=1):
        if stopped and stopped():
            return

        log(f"Consultando relacionados lote {batch_number}: {len(document_ids)} documentos.")
        page = 1
        batch_total: int | None = None
        batch_total_is_explicit = False
        batch_processed = 0
        while True:
            if stopped and stopped():
                return
            try:
                request_started = perf_counter()
                response = client.related_documents_batch(
                    document_ids,
                    scope=options.scope,
                    depe_id=options.depe_id,
                    include_files=True,
                    include_personal=(
                        options.scope == "oficina" and options.include_personal_for_office
                    ),
                    page=page,
                    per_page=related_page_size,
                    with_total=page == 1,
                )
                request_seconds = perf_counter() - request_started
            except SgdApiError as exc:
                if exc.status_code == 404:
                    raise SgdApiError(
                        "El backend no expone el endpoint batch de relacionados: "
                        "POST /api/cargos/documentos/relacionados/batch."
                    ) from exc
                raise

            diagnostics = _batch_diagnostics(response)
            parse_started = perf_counter()
            received_records = _iter_batch_related(response)
            parse_seconds = perf_counter() - parse_started
            returned_count = _returned_count(response)
            if page == 1:
                stats.related_missing_master_id += int(diagnostics.get("missing_master_id") or 0)
                stats.related_mismatched_relation += int(diagnostics.get("mismatched_relation") or 0)
                stats.related_with_files_arrays += int(diagnostics.get("has_files_arrays") or 0)
                batch_total, batch_total_is_explicit = _related_total(response)
                if batch_total_is_explicit:
                    stats.records_total += batch_total
                log(
                    "  Diagnostico lote: "
                    f"masters={diagnostics.get('masters_count') or len(document_ids)}, "
                    f"related_total={batch_total if batch_total_is_explicit else 'no informado'}, "
                    f"returned_count={returned_count}, "
                    f"page={diagnostics.get('page', page)}, "
                    f"per_page={diagnostics.get('per_page', related_page_size)}, "
                    f"has_more_pages={_has_more_pages(response)}, "
                    f"missing_master_id={diagnostics.get('missing_master_id', 0)}, "
                    f"mismatched_relation={diagnostics.get('mismatched_relation', 0)}, "
                    f"has_files_arrays={diagnostics.get('has_files_arrays', 0)}."
                )

            related_records: list[tuple[dict[str, Any], int]] = [
                (document, master_id) for master_id, document in received_records
            ]

            save_started = perf_counter()
            saved = upsert_related_records(
                db_path,
                related_records,
                period=options.period,
                scope=options.scope,
                depe_id=options.depe_id,
            )
            save_seconds = perf_counter() - save_started
            stats.related_documents += saved
            page_processed = max(returned_count, len(related_records), saved)
            stats.records_processed += page_processed
            batch_processed += page_processed
            if not batch_total_is_explicit:
                stats.records_total += page_processed
            log(
                f"  Lote {batch_number} pagina {page}: "
                f"recibidos={len(related_records)}, guardados={saved}, "
                f"avance={batch_processed}/{batch_total if batch_total_is_explicit else batch_processed}, "
                f"tiempos api={request_seconds:.1f}s parse={parse_seconds:.1f}s sqlite={save_seconds:.1f}s."
            )
            if not related_records:
                log(f"  Lote {batch_number} pagina {page}: sin registros parseables. Claves: {_response_keys(response)}.")
            if progress:
                progress(stats.records_processed, stats.records_total, "Documentos relacionados")

            if not _has_more_pages(response) or not related_records:
                break
            page += 1


def _response_total(response: dict[str, Any]) -> int:
    meta = response.get("meta")
    candidates = []
    if isinstance(meta, dict):
        candidates.extend([meta.get("total"), meta.get("total_count")])
    candidates.extend([response.get("total"), response.get("total_count")])
    for value in candidates:
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return 0


def _related_total(response: dict[str, Any]) -> tuple[int, bool]:
    diagnostics = _batch_diagnostics(response)
    candidates = [
        diagnostics.get("related_total"),
        diagnostics.get("total_related"),
        diagnostics.get("total_relacionados"),
        diagnostics.get("related_total_count"),
        diagnostics.get("related_count"),
        diagnostics.get("total"),
        diagnostics.get("total_count"),
    ]
    for value in candidates:
        try:
            if value is not None:
                total = int(value)
                returned = _returned_count(response)
                if _has_more_pages(response) and total <= returned:
                    return total, False
                return total, True
        except (TypeError, ValueError):
            pass
    return len(_iter_batch_related(response)), False


def _returned_count(response: dict[str, Any]) -> int:
    diagnostics = _batch_diagnostics(response)
    candidates = [diagnostics.get("returned_count"), diagnostics.get("count")]
    for value in candidates:
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return len(_iter_batch_related(response))


def _has_more_pages(response: dict[str, Any]) -> bool:
    diagnostics = _batch_diagnostics(response)
    if "has_more_pages" in diagnostics:
        return bool(diagnostics.get("has_more_pages"))
    meta = response.get("meta")
    if isinstance(meta, dict):
        try:
            page = int(meta.get("page") or 1)
            last_page = int(meta.get("last_page") or page)
            return page < last_page
        except (TypeError, ValueError):
            pass
    return False


def _chunks(values: list[int], size: int) -> list[list[int]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _iter_batch_related(response: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    data = response.get("data", [])
    related: list[tuple[int, dict[str, Any]]] = []

    if isinstance(data, dict):
        for master_id, documents in data.items():
            related.extend((int(master_id), document) for document in _as_document_list(documents))
        return related

    for item in data:
        if not isinstance(item, dict):
            continue
        documents = (
            item.get("documents")
            or item.get("related")
            or item.get("relacionados")
            or item.get("items")
            or item.get("data")
        )
        if documents is not None:
            master_id = int(item.get("master_id") or item.get("iddocumento") or item.get("document_id"))
            related.extend((master_id, document) for document in _as_document_list(documents))
            continue
        document = item.get("document") or item.get("documento")
        if isinstance(document, dict):
            master_id = item.get("master_id") or item.get("document_id") or item.get("oper_iddocumento_adj")
            if master_id is not None:
                related.append((int(master_id), document))
            continue
        master_id = item.get("master_id") or item.get("document_id") or item.get("oper_iddocumento_adj")
        if master_id is not None:
            related.append((int(master_id), item))

    return related


def _batch_diagnostics(response: dict[str, Any]) -> dict[str, Any]:
    diagnostics: dict[str, Any] = {}
    meta = response.get("meta")
    if isinstance(meta, dict):
        diagnostics.update(meta)
    for key in (
        "masters",
        "masters_count",
        "related_count",
        "related_total",
        "total_related",
        "total_relacionados",
        "related_total_count",
        "returned_count",
        "count",
        "page",
        "per_page",
        "has_more_pages",
        "missing_master_id",
        "mismatched_relation",
        "has_files_arrays",
    ):
        if key in response:
            diagnostics[key] = response[key]
    return diagnostics


def _response_keys(response: dict[str, Any]) -> str:
    data = response.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return ", ".join(sorted(str(key) for key in data[0].keys()))
    if isinstance(data, dict):
        return f"data: {', '.join(sorted(str(key) for key in data.keys())[:10])}"
    return ", ".join(sorted(str(key) for key in response.keys()))


def _as_document_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        document = value.get("document") or value.get("documento")
        if isinstance(document, dict):
            return [document]
        return [value]
    return []


def run_file_download(
    options: DownloadOptions,
    log: Callable[[str], None],
    stopped: Callable[[], bool] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> FileDownloadStats:
    """Downloads attachments already recorded locally without re-querying document lists."""
    if options.period < MIN_FILE_PERIOD:
        raise SgdApiError(f"La descarga de archivos solo esta disponible desde el periodo {MIN_FILE_PERIOD}.")
    db_path = database_path(options.output_dir)
    if not db_path.exists():
        raise SgdApiError("No existe una base local para el contexto seleccionado.")
    if not context_matches(options.output_dir, period=options.period, scope=options.scope,
                           depe_id=options.depe_id, snapshot=options.context.metadata()):
        raise SgdApiError("El contexto del listado local es antiguo o distinto del seleccionado. "
                          "Ejecute Descargar registros con la configuracion deseada antes de descargar archivos.")

    if progress:
        progress(0, 0, "Preparando inventario local")
    sources = file_download_sources(
        db_path,
        period=options.period,
        scope=options.scope,
        depe_id=options.depe_id,
    )
    names = registrant_names(
        db_path,
        period=options.period,
        scope=options.scope,
        depe_id=options.depe_id,
    )
    valid_sources, excluded_sources = [], []
    for source in sources:
        (valid_sources if _allowed_principal(source[2], options, log) else excluded_sources).append(source)
    tasks = _file_tasks(options.output_dir, valid_sources, options.group_size, names)
    valid_tasks = []
    for task in tasks:
        if options.context.url_agrees(task["file_data"].get("download_url"), task["master_id"]):
            valid_tasks.append(task)
        else:
            log(f"AVISO: archivo apartado antes de solicitar: file_id={task['file_id']}; "
                f"document_id={task['document_id']}; master_id={task['master_id']}; "
                "download_url contradice el contexto guardado. Renueve Descargar registros.")
    excluded = len(tasks) - len(valid_tasks)
    if excluded_sources:
        excluded += len(_file_tasks(options.output_dir, excluded_sources, options.group_size, names))
    tasks = valid_tasks
    stats = FileDownloadStats(files_total=len(tasks))
    stats.files_excluded = excluded
    stats.catalog_file = options.output_dir / "descargas_archivos.sqlite"
    if not tasks:
        log("No hay archivos adjuntos registrados para descargar.")
        if progress:
            progress(0, 0, "Sin archivos adjuntos")
        return stats

    last_progress = 0.0

    def report(done: int, label: str, *, force: bool = False) -> None:
        nonlocal last_progress
        now = perf_counter()
        if progress and (force or now - last_progress >= 0.2):
            progress(done, stats.files_total, label)
            last_progress = now

    def check_cancelled() -> None:
        if stopped and stopped():
            raise DownloadCancelled()

    started = perf_counter()
    pending = []
    try:
        check_cancelled()
        with file_catalog_session(options.output_dir) as connection:
            report(0, "Revisando ubicaciones del catalogo", force=True)
            stats.files_moved = _relocate_downloaded_files(
                options.output_dir, tasks, log, connection=connection, stopped=stopped,
            )
            if stats.files_moved:
                log(f"Archivos reubicados en su nueva carpeta sin volver a descargarlos: {stats.files_moved}.")
            check_cancelled()
            report(0, "Guardando catalogo", force=True)
            for offset in range(0, len(tasks), 500):
                check_cancelled()
                upsert_file_download_tasks(options.output_dir, tasks[offset:offset + 500], connection=connection)
            verified_sizes = verified_file_sizes(connection)
            log(f"Verificando {len(tasks)} archivos existentes sin consultar al servidor.")
            try:
                for index, task in enumerate(tasks, 1):
                    check_cancelled()
                    report(index - 1, f"Verificando existentes: {task['file_name']}", force=index == 1)
                    destination = options.output_dir / task["relative_path"]
                    try:
                        try:
                            actual_size = destination.stat().st_size
                            reason = "archivo local con tamano diferente; se descargara de nuevo"
                        except FileNotFoundError:
                            actual_size = None
                            reason = "archivo ausente en la carpeta local; pendiente de descargar"
                        size = verified_sizes.get(task["relative_path"], task["expected_size"])
                        if actual_size is not None and (size is None or actual_size == size):
                            stats.files_skipped += 1
                            mark_file_download(options.output_dir, task["relative_path"], status="descargado",
                                               connection=connection, commit=False)
                        else:
                            pending.append((task, reason))
                    except OSError as exc:
                        stats.files_failed += 1
                        mark_file_download(options.output_dir, task["relative_path"], status="error",
                                           error=str(exc), connection=connection, commit=False)
                        log(f"Error al verificar archivo {task['file_id']}: {exc}")
                    stats.files_verified = index
                    if index % 500 == 0:
                        report(index, "Guardando catalogo", force=True)
                        connection.commit()
                    if index % 1000 == 0:
                        log(f"Verificados: {index}/{len(tasks)}; omitidos: {stats.files_skipped}; pendientes: {len(pending)}.")
            finally:
                connection.commit()
            log(f"Verificacion local: {perf_counter() - started:.2f}s; omitidos: {stats.files_skipped}; "
                f"pendientes: {len(pending)}; errores: {stats.files_failed}.")
            check_cancelled()
            processed = stats.files_skipped + stats.files_failed
            if not pending:
                report(processed, "Verificacion finalizada: sin descargas", force=True)
                return stats

            # No client is constructed until all local destinations have been checked.
            client = SgdApiClient(options.service_url, token=options.token, timeout=120)
            try:
                report(processed, "Consultando capacidades de descarga", force=True)
                capabilities = client.batch_capabilities(
                    stopped=stopped,
                    log=log,
                    retry_progress=lambda seconds: report(processed, f"Esperando capacidades: {seconds:.0f} s"),
                )
                download_pending(client, options, pending, capabilities, connection, stats, log, report, stopped)
            finally:
                client.session.close()
    except DownloadCancelled:
        stats.cancelled = True
        log("Descarga de archivos cancelada; se conserva el avance local.")
    return stats


def _relocate_downloaded_files(
    output_dir: Path,
    tasks: list[dict[str, Any]],
    log: Callable[[str], None],
    *,
    connection=None,
    stopped: Callable[[], bool] | None = None,
) -> int:
    """Mueve adjuntos ya descargados cuya ruta cambio (por ejemplo, a `_EXTERNOS`).

    La identidad del adjunto es `file_id`, `document_id` y `master_id`. Solo se
    mueve si la ruta nueva aun no existe; el catalogo conserva su estado.
    """
    entries = file_download_entries(output_dir, connection=connection)
    if not entries:
        return 0
    task_paths = {task["relative_path"] for task in tasks}
    catalog_paths = {entry["relative_path"] for entry in entries}
    previous: dict[tuple[Any, Any, Any], list[str]] = defaultdict(list)
    for entry in entries:
        if entry["relative_path"] not in task_paths:
            key = (entry["file_id"], entry["document_id"], entry["master_id"])
            previous[key].append(entry["relative_path"])

    moved = 0
    for task in tasks:
        if stopped and stopped():
            break
        new_relative = task["relative_path"]
        destination = output_dir / new_relative
        if new_relative in catalog_paths or destination.exists():
            continue
        candidates = previous.get((task["file_id"], task["document_id"], task["master_id"]), [])
        for old_relative in list(candidates):
            source = output_dir / old_relative
            if not source.is_file():
                continue
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                source.replace(destination)
            except OSError as exc:
                log(f"  No se pudo reubicar {old_relative}: {exc}")
                break
            rename_file_download(output_dir, old_relative, new_relative, connection=connection)
            candidates.remove(old_relative)
            _remove_empty_parents(source.parent, output_dir)
            moved += 1
            break
    return moved


def _remove_empty_parents(folder: Path, stop_at: Path) -> None:
    stop = stop_at.resolve()
    current = folder
    while True:
        try:
            resolved = current.resolve()
        except OSError:
            return
        if resolved == stop or stop not in resolved.parents:
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _file_tasks(
    output_dir: Path,
    sources: list[tuple[dict[str, Any], int | None, dict[str, Any]]],
    group_size: int,
    names: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    names = names or {}
    tasks_by_path: dict[str, dict[str, Any]] = {}
    for document, master_id, master_document in sources:
        files = document.get("files") or []
        if not isinstance(files, list):
            continue
        base_dir, external = owner_folder(output_dir, master_document, names)
        folder = document_folder(base_dir, master_document, group_size, disambiguate=external)
        prefix = document_name(document) if master_id is not None else None
        document_id = _document_identifier(document)
        if document_id is None:
            continue
        for file_data in files:
            if not isinstance(file_data, dict):
                continue
            file_id = _file_identifier(file_data)
            if file_id is None:
                continue
            name = file_name(file_data, prefix)
            relative_path = str((folder / name).relative_to(output_dir))
            existing = tasks_by_path.get(relative_path)
            if existing and existing["file_id"] != file_id:
                name_path = Path(name)
                name = f"{name_path.stem}_{file_id}{name_path.suffix}"
                relative_path = str((folder / name).relative_to(output_dir))
            tasks_by_path[relative_path] = {
                "relative_path": relative_path,
                "file_id": file_id,
                "document_id": document_id,
                "expediente": next((str(document[key]).strip() for key in
                                    ("docu_idexma", "expediente", "docu_expediente")
                                    if document.get(key) is not None
                                    and str(document[key]).strip().casefold()
                                    not in ("", "null", "undefined")), ""),
                "master_id": master_id,
                "file_name": name,
                "mime_type": str(file_data.get("file_tipo") or file_data.get("mime_type") or ""),
                "expected_size": expected_size(file_data),
                "file_data": file_data,
            }
    return [tasks_by_path[key] for key in sorted(tasks_by_path)]


def _file_identifier(file_data: dict[str, Any]) -> int | None:
    for key in ("id", "idfile", "file_id", "archivo_id"):
        try:
            value = file_data.get(key)
            if value is not None and str(value).strip():
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _document_identifier(document: dict[str, Any]) -> int | None:
    for key in ("iddocumento", "document_id", "id_documento", "docu_id", "id"):
        try:
            value = document.get(key)
            if value is not None and str(value).strip():
                return int(value)
        except (TypeError, ValueError):
            continue
    return None
