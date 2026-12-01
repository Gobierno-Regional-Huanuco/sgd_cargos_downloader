"""Validate the untrusted batch v1 archive before exposing staged files."""
from __future__ import annotations

import hashlib
import json
import re
import stat
import zipfile
from pathlib import Path

from cargos_downloader.api import SgdApiError, DownloadCancelled


def validate_archive(archive: Path, staging: Path, items: list[dict], context: dict,
                     max_bytes: int, stopped=None) -> list[dict]:
    def check(condition):
        if not condition:
            raise SgdApiError("Paquete de lotes invalido; se conservan los destinos existentes.")

    def cancel():
        if stopped and stopped():
            raise DownloadCancelled()

    def integer(value):
        return type(value) is int and value >= 0

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            check(key not in result)
            result[key] = value
        return result

    try:
        with zipfile.ZipFile(archive) as package:
            entries = package.infolist()
            names = [entry.filename for entry in entries]
            check(len(entries) <= len(items) + 1 and len(set(names)) == len(names))
            check(names.count("manifest.json") == 1)
            for entry in entries:
                mode = stat.S_IFMT(entry.external_attr >> 16)
                check(mode in (0, stat.S_IFREG) and not entry.is_dir())
                check(not entry.flag_bits & 1)
                check(entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
            manifest_entry = package.getinfo("manifest.json")
            check(manifest_entry.file_size <= 1024 * 1024)
            check(sum(entry.file_size for entry in entries) <= max_bytes + 1024 * 1024)
            manifest = json.loads(package.read(manifest_entry), object_pairs_hook=unique_object)
            check(type(manifest) is dict and type(manifest.get("version")) is int
                  and manifest["version"] == 1 and manifest.get("context") == context)
            check(all(type(manifest["context"].get(key)) is type(value) for key, value in context.items()))
            results = manifest.get("results")
            check(type(results) is list and len(results) == len(items))
            check(type(manifest.get("requested_count")) is int
                  and manifest["requested_count"] == len(items))
            expected_names = {"manifest.json"}
            total = success = 0
            for index, (item, result) in enumerate(zip(items, results)):
                check(type(result) is dict and type(result.get("index")) is int and result["index"] == index)
                for key in ("request_id", "file_id", "master_id"):
                    check(key in result and type(result[key]) is type(item[key]) and result[key] == item[key])
                if result.get("status") == "error":
                    check("entry" not in result and type(result.get("error")) is dict)
                    check(result["error"].get("code") in ("not_found_or_forbidden", "file_missing", "read_error"))
                    continue
                check(result.get("status") == "ok")
                name = f"files/{index:04d}.bin"
                check(result.get("entry") == name and name in names)
                size = result.get("size_bytes")
                check(integer(size) and size <= max_bytes)
                check(type(result.get("sha256")) is str
                      and re.fullmatch(r"[a-fA-F0-9]{64}", result["sha256"]) is not None)
                check(package.getinfo(name).file_size == size)
                expected_names.add(name)
                total += size
                success += 1
            check(set(names) == expected_names and total <= max_bytes)
            for field, expected in (("success_count", success), ("error_count", len(items) - success),
                                    ("total_size_bytes", total)):
                check(integer(manifest.get(field)) and manifest[field] == expected)
            # Stage every successful entry first: invalid later entries cannot overwrite earlier destinations.
            for result in results:
                cancel()
                if result["status"] != "ok":
                    continue
                digest = hashlib.sha256()
                count = 0
                target = staging / f"{result['index']}.verified"
                with package.open(result["entry"]) as source, target.open("wb") as output:
                    while chunk := source.read(256 * 1024):
                        cancel()
                        count += len(chunk)
                        check(count <= result["size_bytes"])
                        digest.update(chunk)
                        output.write(chunk)
                check(count == result["size_bytes"] and digest.hexdigest() == result["sha256"].lower())
            return results
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, RuntimeError, NotImplementedError) as exc:
        if isinstance(exc, SgdApiError):
            raise
        raise SgdApiError("ZIP o manifiesto invalido; no se incorporaron archivos.") from exc
