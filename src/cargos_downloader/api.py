from __future__ import annotations

import hashlib
import math
import random
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin
from cargos_downloader.request_context import parse_bool

import requests


class SgdApiError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class DownloadCancelled(Exception):
    """Cooperative cancellation; never a failed download."""


class SgdApiClient:
    def __init__(self, service_url: str, token: str | None = None, timeout: int = 45, max_retries: int = 6):
        self.service_url = service_url.rstrip("/") + "/"
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        if token:
            self.set_token(token)

    def set_token(self, token: str) -> None:
        self.session.headers.update({"Authorization": f"Bearer {token}"})

    def login(self, username: str, password: str) -> dict[str, Any]:
        payload = self._request(
            "POST",
            "api/cargos/login",
            json={"adm_email": username, "password": password},
        )
        token = payload.get("token")
        if not token:
            raise SgdApiError("El servicio no devolvio token de acceso.")
        self.set_token(token)
        return payload

    def logout(self) -> None:
        try:
            self._request("POST", "api/cargos/logout")
        except SgdApiError:
            pass

    def me(self) -> dict[str, Any]:
        return self._request("GET", "api/cargos/me")

    def offices(self) -> list[dict[str, Any]]:
        return self._request("GET", "api/cargos/oficinas").get("data", [])

    def documents(
        self,
        *,
        scope: str,
        depe_id: int,
        page: int,
        per_page: int,
        fecha_desde: str | None = None,
        fecha_hasta: str | None = None,
        include_files: bool = True,
        include_personal: bool = False,
        with_total: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "scope": scope,
            "depe_id": depe_id,
            "page": page,
            "per_page": per_page,
            "include_files": int(include_files),
        }
        if fecha_desde:
            params["fecha_desde"] = fecha_desde
        if fecha_hasta:
            params["fecha_hasta"] = fecha_hasta
        params["include_personal"] = int(parse_bool(include_personal))
        if with_total:
            params["with_total"] = 1
        return self._request("GET", "api/cargos/documentos", params=params)

    def related_documents(
        self,
        document_id: int,
        *,
        scope: str,
        depe_id: int,
        page: int,
        per_page: int,
        include_files: bool = True,
        include_personal: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"api/cargos/documentos/{document_id}/relacionados",
            params={
                "scope": scope,
                "depe_id": depe_id,
                "page": page,
                "per_page": per_page,
                "include_files": int(include_files),
                "include_personal": int(parse_bool(include_personal)),
            },
        )

    def related_documents_batch(
        self,
        document_ids: list[int],
        *,
        scope: str,
        depe_id: int,
        include_files: bool = True,
        include_personal: bool = False,
        page: int = 1,
        per_page: int = 500,
        with_total: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scope": scope,
            "depe_id": depe_id,
            "document_ids": document_ids,
            "include_files": int(include_files),
            "page": page,
            "per_page": per_page,
            "with_total": int(with_total),
        }
        payload["include_personal"] = parse_bool(include_personal)
        return self._request(
            "POST",
            "api/cargos/documentos/relacionados/batch",
            json=payload,
        )

    def download_file(
        self,
        file_id: int,
        destination: Path,
        *,
        scope: str,
        depe_id: int,
        master_id: int | None = None,
        include_personal: bool = False,
        progress: Callable[[int], None] | None = None,
        stopped: Callable[[], bool] | None = None,
        retry_progress: Callable[[float], None] | None = None,
        expected_bytes: int | None = None,
    ) -> dict:
        # expected_bytes is retained for older callers; historical file_size is not authoritative.
        params: dict[str, Any] = {"scope": scope, "depe_id": depe_id}
        if master_id:
            params["master_id"] = master_id
        params["include_personal"] = int(parse_bool(include_personal))

        url = self._url(f"api/cargos/archivos/{file_id}/download")
        self._check_cancelled(stopped)
        try:
            response = self._send_with_retries(
                "GET", url, params=params, stream=True, headers={"Accept-Encoding": "identity"},
                stopped=stopped, retry_progress=retry_progress,
            )
            with closing(response):
                if response.status_code != 200:
                    raise self._error_from_response(response)
                self._check_cancelled(stopped)
                encoded = response.headers.get("Content-Encoding", "identity")
                if encoded not in ("identity", ""):
                    raise SgdApiError("Codificacion externa inesperada en descarga individual.")
                length = response.headers.get("Content-Length")
                try:
                    length = int(length) if length is not None else None
                    if length is not None and length < 0:
                        raise ValueError()
                except (TypeError, ValueError) as exc:
                    raise SgdApiError("Content-Length invalido.") from exc
                destination.parent.mkdir(parents=True, exist_ok=True)
                partial = destination.with_name(destination.name + ".part")
                received = 0
                digest = hashlib.sha256()
                with partial.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 256):
                        self._check_cancelled(stopped)
                        if chunk:
                            handle.write(chunk)
                            received += len(chunk)
                            digest.update(chunk)
                            if progress:
                                progress(len(chunk))
                            self._check_cancelled(stopped)
                self._check_cancelled(stopped)
                if length is not None and received != length:
                    raise SgdApiError("Tamano recibido distinto del esperado; se conserva el archivo parcial.")
                partial.replace(destination)
                return {"size_bytes": received, "sha256": digest.hexdigest(), "source": "individual"}
        except requests.RequestException as exc:
            self._check_cancelled(stopped)
            raise SgdApiError("Fallo de conexion durante la descarga del archivo.") from exc

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self._send_with_retries(method, self._url(path), **kwargs)
        if response.status_code >= 400:
            raise self._error_from_response(response)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise SgdApiError("El servicio devolvio una respuesta no JSON.") from exc

    def _url(self, path: str) -> str:
        return urljoin(self.service_url, path.lstrip("/"))

    def batch_capabilities(self, stopped=None, retry_progress=None, log=None) -> dict | None:
        path = "api/cargos/archivos/download/batch"
        def diagnostic(message):
            if log:
                log(f"Diagnostico lotes: {message}")

        diagnostic(f"consultando GET /{path}.")
        with closing(self._send_with_retries("GET", self._url(path), stopped=stopped,
                                            retry_progress=retry_progress)) as response:
            diagnostic(f"capacidades respondio HTTP {response.status_code}.")
            if response.status_code in (404, 405):
                diagnostic("ruta de lotes no disponible; comprobando GET /api/cargos/me.")
                try:
                    self.me()  # A missing route alone is not proof of a compatible old server.
                except SgdApiError as exc:
                    diagnostic(f"comprobacion /me fallo (HTTP {exc.status_code or 'no disponible'}); "
                               "no se habilita la alternativa individual.")
                    raise
                diagnostic(f"/me confirmado. Modo individual por HTTP {response.status_code} en capacidades. "
                           "Revisar ruta publicada, cache de rutas, proxy e instancia del servicio.")
                return None
            if response.status_code != 200:
                diagnostic("error HTTP en capacidades; no se interpreta como ausencia de soporte.")
                raise self._error_from_response(response)
            try:
                data = response.json()
                header = response.headers.get("X-Cargo-Batch-Version")
                diagnostic("cabecera X-Cargo-Batch-Version: " +
                           ("1." if header == "1" else "ausente." if header is None else "no compatible."))
                if (type(data) is not dict or type(data.get("version")) is not int or data["version"] != 1
                        or response.headers.get("X-Cargo-Batch-Version") != "1"
                        or type(data.get("available")) is not bool):
                    raise ValueError()
                if not data["available"]:
                    diagnostic("version=1; available=false. El servidor declara lotes deshabilitados; "
                               "se usara descarga individual. Segun el contrato, comprobar ZipArchive "
                               "en el PHP que atiende HTTP (PHP-FPM), no solo en CLI.")
                    return None
                for key in ("max_files", "max_bytes", "max_archive_bytes", "requests_per_minute",
                            "bytes_per_minute", "prepare_seconds", "send_seconds"):
                    if type(data.get(key)) is not int or data[key] <= 0:
                        raise ValueError()
                if data.get("method") != "POST" or data.get("path") != "/" + path:
                    raise ValueError()
            except (ValueError, TypeError) as exc:
                diagnostic("JSON, version o limites incompatibles; se detiene sin alternativa individual.")
                raise SgdApiError("Capacidades de lotes incompatibles o invalidas.") from exc
            diagnostic(f"version=1; available=true; max_files={data['max_files']}; "
                       f"max_bytes={data['max_bytes']}; max_archive_bytes={data['max_archive_bytes']}; "
                       f"requests_per_minute={data['requests_per_minute']}; "
                       f"bytes_per_minute={data['bytes_per_minute']}. "
                       f"Se usaran lotes de hasta {min(10, data['max_files'])} archivos.")
            return data

    def wait_download(self, seconds, stopped=None, progress=None):
        deadline = time.monotonic() + seconds
        while True:
            self._check_cancelled(stopped)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if progress:
                progress(remaining)
            time.sleep(min(0.1, remaining))

    def download_batch(self, items, context, destination, capabilities, stopped=None,
                       progress=None, retry_progress=None):
        limit = min(capabilities["max_archive_bytes"], 512 * 1024 * 1024)
        for attempt in range(3):
            self._check_cancelled(stopped)
            try:
                with closing(self.session.post(
                    self._url("api/cargos/archivos/download/batch"),
                    json={"context": context, "items": items}, stream=True,
                    headers={"Accept": "application/zip, application/json", "Accept-Encoding": "identity"},
                    timeout=(30, min(capabilities["prepare_seconds"] + capabilities["send_seconds"] + 30, 600)),
                )) as response:
                    if response.status_code != 200:
                        error = self._error_from_response(response)
                        if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                            delay = self._retry_delay(attempt, response) + random.uniform(0.1, 0.5)
                            response.close()
                            self.wait_download(delay, stopped, retry_progress)
                            continue
                        raise error
                    if (response.headers.get("X-Cargo-Batch-Version") != "1"
                            or response.headers.get("Content-Type", "").split(";")[0].strip() != "application/zip"
                            or response.headers.get("Content-Encoding", "identity") not in ("", "identity")):
                        raise SgdApiError("Respuesta de lote incompatible.")
                    try:
                        length = int(response.headers["Content-Length"])
                    except (KeyError, ValueError, TypeError) as exc:
                        raise SgdApiError("El paquete no informa un Content-Length valido.") from exc
                    if not 0 < length <= limit:
                        raise SgdApiError("El paquete supera el limite local de bytes.")
                    count = 0
                    with destination.open("wb") as output:
                        for chunk in response.iter_content(256 * 1024):
                            self._check_cancelled(stopped)
                            count += len(chunk)
                            if count > length or count > limit:
                                raise SgdApiError("El paquete supera el tamano anunciado.")
                            output.write(chunk)
                            if progress:
                                progress(count)
                    self._check_cancelled(stopped)
                    if count != length:
                        raise SgdApiError("Paquete truncado.")
                    return
            except requests.RequestException as exc:
                self._check_cancelled(stopped)
                if attempt == 2:
                    raise SgdApiError("Fallo de red al recibir el lote.") from exc
                self.wait_download(2 * (attempt + 1), stopped, retry_progress)

    @staticmethod
    def _check_cancelled(stopped: Callable[[], bool] | None) -> None:
        if stopped and stopped():
            raise DownloadCancelled()

    def _send_with_retries(
        self, method: str, url: str, *,
        stopped: Callable[[], bool] | None = None,
        retry_progress: Callable[[float], None] | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        for attempt in range(self.max_retries + 1):
            self._check_cancelled(stopped)
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)
            if response.status_code != 429 or attempt >= self.max_retries:
                return response
            delay = self._retry_delay(attempt, response)
            response.close()
            deadline = time.monotonic() + delay
            while True:
                self._check_cancelled(stopped)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if retry_progress:
                    retry_progress(remaining)
                time.sleep(min(0.1, remaining))
            if retry_progress:
                retry_progress(0)
        return response

    @staticmethod
    def _retry_delay(attempt: int, response: requests.Response) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                delay = float(retry_after)
                if math.isfinite(delay):
                    return max(1.0, delay)
            except ValueError:
                pass
        return min(2.0 * (attempt + 1), 30.0)

    @staticmethod
    def _error_from_response(response: requests.Response) -> SgdApiError:
        payload: Any = None
        message = f"Error HTTP {response.status_code}"
        try:
            payload = response.json()
            if isinstance(payload, dict):
                message = str(payload.get("message", message))
        except ValueError:
            if response.text:
                message = response.text[:300]
        return SgdApiError(message, response.status_code, payload)
