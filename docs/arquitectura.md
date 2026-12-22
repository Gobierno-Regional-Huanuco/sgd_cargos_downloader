# Arquitectura

## Proposito

SGD Cargos Downloader es una aplicacion de escritorio Windows que consume la
API existente del SGD. Registra los documentos de oficina, personales y
externos que el SGD entrega para el contexto, conserva una copia local por
usuario y contexto, exporta un libro Excel y descarga los adjuntos que ya
fueron inventariados.

La aplicacion no publica una API ni accede directamente a la base de datos del
SGD. El SGD conserva la autoridad sobre autenticacion, permisos, documentos y
archivos remotos.

## Stack

- Python y PySide6 para la aplicación de escritorio.
- `requests` para el consumo HTTP autenticado del SGD.
- SQLite para el registro local y el catálogo de archivos descargados.
- Biblioteca estándar (`zipfile` y XML) para generar el XLSX del formato de
  cargos, sin dependencias adicionales.
- `unittest` para las pruebas automatizadas de `tests/`.

## Componentes

```text
Usuario
  -> PySide6 MainWindow
     -> SgdApiClient -> API /api/cargos del SGD
     -> downloader -> SQLite local y archivos locales
     -> excel_exporter -> libro XLSX
```

| Componente | Responsabilidad | Limite |
| --- | --- | --- |
| `ui.py` | Interaccion, sesion, hilos, progreso y vistas previas | No implementa consultas HTTP ni SQL de dominio |
| `api.py` | Autenticacion y transporte HTTP con reintentos de 429 | No interpreta exportacion ni guarda datos locales |
| `downloader.py` | Sincronizacion paginada, relaciones por lote y descarga reanudable | No dibuja UI |
| `storage.py` | Esquema SQLite, migracion, contexto y catalogo de archivos | No conoce widgets ni credenciales |
| `batch_download.py` | Cola secuencial, division de lotes e incorporacion por destino | Transporte delegado al cliente HTTP |
| `batch_archive.py` | Validacion ZIP, manifiesto, CRC y SHA-256 | No adopta rutas remotas como destinos |
| `excel_exporter.py` | Vista previa y XLSX de documentos principales | No consulta al SGD |
| `classification.py` | Origen y usuario que registra de cada documento | No lee SQLite ni archivos |
| `config.py` | Preferencias locales y URL portable del servicio | No guarda claves ni tokens |
| `request_context.py` | Instantanea inmutable, tipos y procedencia del listado | No consulta permisos remotos ni usa tokens como identidad |

## Flujo global

1. La aplicacion carga `sgd_service.json` junto al ejecutable. Si falta una URL,
   la solicita antes de iniciar sesion.
2. El usuario inicia sesion ante el SGD y selecciona oficina, alcance y periodo.
3. `Descargar registros` consulta principales por paginas y relacionados por
   lotes, guardandolos en `cargos_sgd.sqlite`.
4. Desde el periodo 2023, `Descargar archivos` usa los arreglos `files` guardados,
   verifica primero los destinos locales y despues descarga solo los pendientes.
   Reutiliza una
   conexion a `descargas_archivos.sqlite` y agrupa las confirmaciones locales.
   Si quedan pendientes negocia lotes v1 de hasta 10; conserva GET individual
   segun las reglas de compatibilidad de [api.md](api.md). Para periodos
   anteriores solo se sincronizan registros.
5. `Exportar Excel` genera un unico reporte de principales por tipo documental,
   con una hoja de externos y columnas de origen y usuario que registra. La
   clasificacion compartida por Excel y adjuntos vive en `classification.py`.

## Limites De Contexto

La salida activa siempre se delimita por usuario, periodo y alcance:

```text
{destino_raiz}\{usuario}\{periodo}\{personal|oficina}
```

La procedencia completa del listado se guarda en SQLite segun
[modelo-datos.md](modelo-datos.md). Antes de leer la seleccion para vista previa
o descarga, debe coincidir con el contexto activo. Cambiar periodo, alcance,
oficina o personales exige renovar la seleccion; otro servidor o identidad
conocidos requieren una carpeta distinta. Los workers conservan sus opciones
inmutables, sin leer controles modificados durante una operacion.

## Concurrencia Y Recuperacion

Las operaciones largas se ejecutan en `QThread`; la UI recibe senales de
progreso y log. La verificacion limita el progreso a cinco actualizaciones por
segundo, salvo cambios de fase, y resume omitidos cada 1000 archivos. La
cancelacion se observa entre verificaciones, bloques de transferencia y durante
esperas de reintento; no interrumpe llamadas de red o disco bloqueadas. Cada
archivo se escribe primero como `.part` y el catalogo permite reanudar despues.

Las decisiones funcionales estan en
[context.md](../src/cargos_downloader/context.md). El detalle de tablas esta en
[modelo-datos.md](modelo-datos.md).
