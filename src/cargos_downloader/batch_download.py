"""Sequential batch queue, bounded retries and atomic per-destination installation."""
from collections import deque
from datetime import datetime, timezone
from itertools import count
import json
from pathlib import Path
from tempfile import TemporaryDirectory, NamedTemporaryFile, mkdtemp
import time
import zipfile

from cargos_downloader.api import SgdApiError, DownloadCancelled
from cargos_downloader.config import service_config_path
from cargos_downloader.batch_archive import validate_archive
from cargos_downloader.storage import mark_file_download, record_verified_file


def file_label(task):
    label = (f"archivo {task['file_id']} | Reg. SGD: {task['document_id']}"
             f" | Expediente: {task.get('expediente') or 'no disponible'}")
    if task.get("master_id") is not None:
        label += f" | Reg. SGD principal: {task['master_id']}"
    return label


def save_failed_manifest(archive, context, items, group, log):
    """Preserve an already validated manifest, without attachments or credentials."""
    try:
        with zipfile.ZipFile(archive) as package:
            manifest = package.read("manifest.json")
        now = datetime.now(timezone.utc)
        root = service_config_path().parent / "diagnosticos" / "lotes"
        root.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix=now.strftime("%Y%m%dT%H%M%S-%fZ-"), dir=root))
        request = {
            "captured_at_utc": now.isoformat(),
            "context": context,
            "items": items,
            "documents": [
                {"request_id": item["request_id"], "document_id": task["document_id"],
                 "expediente": task.get("expediente") or None}
                for item, (task, _) in zip(items, group)
            ],
        }
        (directory / "solicitud.json").write_text(
            json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        path = directory / "manifest.json"
        path.write_bytes(manifest)
        log(f"Diagnostico del lote guardado: {path}")
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        log(f"No se pudo guardar el diagnostico del lote ({type(exc).__name__}); "
            "se continuara procesando sus resultados.")


def download_pending(client, options, pending, capabilities, connection, stats, log, report, stopped):
    context = options.context.payload()
    batch_size = min(10, capabilities["max_files"]) if capabilities else 1
    queue = deque((pending[i:i + batch_size], 0, capabilities is not None)
                  for i in range(0, len(pending), batch_size))
    next_request = 0.0
    request_ids = count()

    def cancel():
        if stopped and stopped():
            raise DownloadCancelled()

    def status(label):
        report(stats.files_skipped + stats.files_downloaded + stats.files_failed, label, force=True)

    def waiting(seconds):
        report(stats.files_skipped + stats.files_downloaded + stats.files_failed,
               f"Esperando cuota o reintento: {seconds:.0f} s")

    def success(task, metadata):
        record_verified_file(connection, task["relative_path"], metadata["size_bytes"],
                             metadata["sha256"], metadata.get("source", "batch_v1"))
        mark_file_download(options.output_dir, task["relative_path"], status="descargado",
                           attempted=True, connection=connection)
        stats.files_downloaded += 1

    def failure(task, message, request_id=None):
        mark_file_download(options.output_dir, task["relative_path"], status="error", error=message,
                           attempted=True, connection=connection)
        stats.files_failed += 1
        explanation = {
            "not_found_or_forbidden": "Archivo no encontrado o sin permiso en el contexto solicitado",
            "file_missing": "Archivo no disponible en el almacenamiento del servidor",
            "read_error": "El servidor no pudo leer el archivo",
        }.get(message)
        detail = f"{message} ({explanation})" if explanation else message
        correlation = f" | request_id={request_id}" if request_id is not None else ""
        log(f"Error {file_label(task)}{correlation}: {detail}")

    log(f"Modo de descarga: {'lotes de hasta ' + str(batch_size) if capabilities else 'individual compatible'}.")
    log(f"Contexto guardado: scope={context['scope']}; depe_id={context['depe_id']}; "
        f"include_personal={str(context['include_personal']).lower()}.")
    while queue:
        cancel()
        group, retries, use_batch = queue.popleft()
        if not use_batch:
            task, reason = group[0]
            status(f"Descargando archivo {task['file_id']}: esperando respuesta")
            log(f"Iniciando {file_label(task)}: {reason}.")
            received = 0

            def progress(count):
                nonlocal received
                received += count
                report(stats.files_skipped + stats.files_downloaded + stats.files_failed,
                       f"Descargando archivo {task['file_id']}: {received:,} bytes")

            try:
                metadata = client.download_file(task["file_id"], options.output_dir / task["relative_path"],
                    scope=options.scope, depe_id=options.depe_id, master_id=task["master_id"],
                    include_personal=context["include_personal"], stopped=stopped,
                    progress=progress, retry_progress=waiting)
                success(task, metadata)
                log(f"Descargado {file_label(task)}.")
            except (SgdApiError, OSError) as exc:
                if isinstance(exc, SgdApiError) and exc.status_code in (401, 403, 429):
                    raise
                failure(task, str(exc))
            continue

        client.wait_download(max(0, next_request - time.monotonic()), stopped, waiting)
        items = [{"request_id": f"r{next(request_ids)}", "file_id": task["file_id"], "master_id": task["master_id"]}
                 for task, _ in group]
        status(f"Preparando lote de {len(group)} archivos en el servidor")
        log(f"Solicitando lote de {len(group)} archivos.")
        for item, (task, reason) in zip(items, group):
            log(f"En lote: request_id={item['request_id']} | {file_label(task)}; motivo: {reason}.")
        try:
            with TemporaryDirectory(prefix="cargos-batch-") as temporary:
                staging = Path(temporary)
                archive = staging / "batch.zip"
                client.download_batch(items, context, archive, capabilities, stopped,
                    lambda count: report(stats.files_skipped + stats.files_downloaded + stats.files_failed,
                                         f"Recibiendo lote: {count:,} bytes"), waiting)
                status("Validando manifiesto y archivos del lote")
                results = validate_archive(archive, staging, items, context,
                                           min(capabilities["max_bytes"], 512 * 1024 * 1024), stopped)
                if any(result["status"] == "error" for result in results):
                    save_failed_manifest(archive, context, items, group, log)
                retry_items = []
                for result, (task, reason) in zip(results, group):
                    cancel()
                    if result["status"] == "error":
                        code = result["error"]["code"]
                        if code == "read_error" and retries < 1:
                            retry_items.append((task, reason))
                            log(f"Reintentando {file_label(task)}: read_error.")
                        else:
                            failure(task, code, result["request_id"])
                        continue
                    destination = options.output_dir / task["relative_path"]
                    temporary_file = None
                    try:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with NamedTemporaryFile(dir=destination.parent, prefix=".cargo-", suffix=".part",
                                                delete=False) as output:
                            temporary_file = Path(output.name)
                            with (staging / f"{result['index']}.verified").open("rb") as source:
                                while chunk := source.read(256 * 1024):
                                    cancel()
                                    output.write(chunk)
                        cancel()
                        temporary_file.replace(destination)
                        success(task, result)
                    except OSError as exc:
                        failure(task, str(exc))
                    finally:
                        if temporary_file is not None:
                            temporary_file.unlink(missing_ok=True)
                total = sum(result.get("size_bytes", 0) for result in results)
                next_request = time.monotonic() + max(60 / capabilities["requests_per_minute"],
                                                       60 * total / capabilities["bytes_per_minute"])
                if retry_items:
                    queue.append((retry_items, retries + 1, True))
                log(f"Lote procesado: {len(results)} resultados; descargados acumulados: {stats.files_downloaded}.")
        except SgdApiError as exc:
            code = exc.payload.get("code") if isinstance(exc.payload, dict) else None
            if exc.status_code == 413 and code == "batch_too_large":
                next_request = time.monotonic() + 60 / capabilities["requests_per_minute"]
                if len(group) == 1:
                    queue.appendleft((group, 0, False))
                    log("Archivo mayor al limite del lote; se usara descarga individual.")
                else:
                    middle = len(group) // 2
                    queue.appendleft((group[middle:], retries, True))
                    queue.appendleft((group[:middle], retries, True))
                    log("Lote demasiado grande; dividido en dos.")
            else:
                raise  # Global/protocol failures do not turn into thousands of individual requests.
    status("Archivos procesados")
