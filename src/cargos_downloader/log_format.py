"""Readable action labels shared by the GUI and its plain-text log."""
from html import escape


def format_log(message: str, *, dark: bool, level: str | None = None) -> tuple[str, str]:
    text = message.strip()
    normalized = text.casefold()
    if level is None:
        if normalized.startswith(("error:", "error ")):
            level = "ERROR"
        elif normalized.startswith(("no se pudo", "aviso", "advertencia", "reintentando",
                                    "cancelacion", "archivos cancelados", "descarga cancelada",
                                    "descarga de archivos cancelada", "lote demasiado grande",
                                    "archivo mayor al limite")):
            level = "AVISO"
        elif normalized.startswith(("descargado ", "sesión iniciada", "excel generado",
                                    "diagnostico del lote guardado")):
            level = "OK"
        else:
            level = "INFO"
    colors = ({"INFO": "#93c5fd", "OK": "#86efac", "AVISO": "#fde047", "ERROR": "#fca5a5"}
              if dark else
              {"INFO": "#1e40af", "OK": "#166534", "AVISO": "#854d0e", "ERROR": "#b91c1c"})
    color = colors[level]
    plain = f"[{level}] {text}"
    # Remote text and filenames must never be interpreted as HTML by QTextEdit.
    html = f'<span style="color:{color}; white-space:pre-wrap">{escape(plain)}</span>'
    return plain, html
