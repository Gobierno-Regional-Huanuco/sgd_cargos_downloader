# Procedimientos

## Mantenimiento de memoria

Antes de modificar un flujo funcional, revisar [guia_IA.md](guia_IA.md) y el
`context.md` del módulo afectado. Actualizar arquitectura, contrato externo,
modelo de datos y contexto cuando cambie su comportamiento real. Ejecutar el
validador y la compilación antes de cerrar el trabajo.

## Instalar Entorno (Primera Vez)

Requiere Python 3.10 o superior instalado y disponible en el `PATH` (ver
[entorno.md](entorno.md)). En los comandos, `<ruta-del-proyecto>` es la
carpeta donde se clono este repositorio; no depende de una unidad ni ruta
fija.

En PowerShell (Windows):

```powershell
cd <ruta-del-proyecto>
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

En Bash/Linux o WSL:

```bash
cd <ruta-del-proyecto>
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

El `.venv` es local a cada sistema operativo; no se comparte entre Windows y
WSL. Verificar la instalacion:

```powershell
.\.venv\Scripts\python.exe -c "import PySide6, requests; print('OK')"
```

Con el entorno creado, la app necesita ademas `sgd_service.json` con la URL del
SGD (ver [entorno.md](entorno.md)); si falta, la aplicacion la pide al iniciar.
Para verificar que el SGD configurado responde antes de abrir la interfaz, ver
[pruebas-conexion-sgd.md](pruebas-conexion-sgd.md).

## Ejecutar En Desarrollo

En PowerShell:

```powershell
cd <ruta-del-proyecto>
.\.venv\Scripts\Activate.ps1
$env:PYTHONPATH = "src"
python -m cargos_downloader.main
```

El script equivalente es `./scripts/run_dev.ps1`. En Linux o WSL se usa
`scripts/run_dev.sh` con un entorno virtual creado para ese sistema.

## Empaquetar Y Distribuir

```powershell
.\scripts\build_windows.ps1
```

Si el entorno virtual ya tiene las dependencias verificadas y la construccion
debe ejecutarse sin consultar la red:

```powershell
.\scripts\build_windows.ps1 -SkipDependencyInstall
```

La distribucion requiere ambos archivos de `dist`:

```text
SGD-Cargos-Downloader.exe
sgd_service.json
```

Antes de entregar, abrir el ejecutable en una carpeta limpia, verificar que
solicita una URL si falta el JSON y comprobar que puede guardar una URL valida.
El script tambien genera un paquete versionado y su checksum en
`dist\releases`.

## Publicar Una Version

1. Definir la version en `src/cargos_downloader/__init__.py` usando SemVer.
   Usar `-rc.N` mientras sea una version candidata.
2. Registrar los cambios de la version en `CHANGELOG.md`.
3. Ejecutar las validaciones tecnicas y la prueba manual minima.
4. Ejecutar `scripts\build_windows.ps1` en una copia limpia del repositorio.
5. Abrir el ejecutable generado y confirmar que el titulo y las propiedades de
   Windows muestran la version esperada.
6. Verificar el ZIP contra el archivo `.sha256.txt` con `Get-FileHash`.
7. Crear un tag Git anotado con el mismo numero, por ejemplo
   `v0.1.0-rc.1`, solo sobre el commit validado.
8. Entregar primero a validacion interna, despues al piloto autorizado y
   finalmente al grupo general cuando el candidato sea aprobado.

No reutilizar una version ni reemplazar sus artefactos una vez distribuidos. Si
aparece una correccion, incrementar `rc`, `patch`, `minor` o `major` segun el
impacto y construir un paquete nuevo.

## Actualizar Y Revertir

Para actualizar una instalacion existente, cerrar la aplicacion, conservar
`sgd_service.json` y las carpetas de datos locales, respaldar el ejecutable
anterior y reemplazar unicamente `SGD-Cargos-Downloader.exe`.

Si la validacion falla, cerrar la aplicacion y restaurar el ejecutable anterior.
No restaurar una base SQLite antigua sobre una base ya migrada: las migraciones
del esquema local avanzan y su compatibilidad debe verificarse como parte de
cada release.

## Validacion Tecnica

Compilar los modulos Python:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m compileall -q src
```

Ejecutar las pruebas automatizadas (usan directorios temporales y no consultan
el SGD):

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

En Bash o WSL: `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests`.

El validador de memoria es de solo lectura y requiere Git Bash o WSL:

```bash
scripts/validate-project-memory
```

La copia local del validador ignora `gestionar-memoria-viva-proyecto` porque es
la herramienta de instalación con plantillas intencionales, no código ni
documentación del producto. La excepción se limita a esa carpeta.

Ejecutar Markdownlint desde una herramienta disponible en el entorno. Si no se
instala Node o Markdownlint, declararlo como validacion omitida; no presentar
esa ausencia como conformidad.

## Prueba Manual Minima

Para verificar procedencia de listados ejecutar
`python -m unittest discover -s tests -p test_listing_context.py`.
Tras actualizar una base antigua, ejecutar primero **Descargar registros** con
la opcion de personales deseada y luego **Descargar archivos**. Repetir cambiando
personales: la vista previa anterior no debe reutilizarse y se requiere renovar
el listado. Confirmar en el detalle el contexto guardado y los request_id.
Los tests usan transporte simulado; no acreditan permisos ni relaciones reales
del servidor. Revisar esos casos con el operador en la integracion autorizada.

Para lotes ejecutar tambien `python -m unittest discover -s tests -p test_batch_download.py`.
Con el backend desplegado iniciar desde `scripts/run_dev.ps1`, usar el mismo
contexto y pulsar Descargar archivos. Confirmar el log de modo lotes de hasta 10,
recepcion, validacion y resultados. Repetir: los archivos validados deben omitirse
aunque file_size historico difiera. Probar cancelacion y reanudacion. Esperas de
cuota son normales; defaults del servidor admiten seis lotes por minuto. El
ejecutable distribuido requiere una construccion posterior para incluir cambios.

Para validar la descarga de archivos optimizada, ejecutar primero
`python -m unittest discover -s tests -p test_file_download.py` con el entorno
activado y `PYTHONPATH=src`. Usa HTTP simulado y archivos temporales: comprueba
cero solicitudes con existentes validos, pendientes mixtos, conexiones y
transacciones del catalogo, fechas estables, cancelacion, `429` y parciales.

En una prueba real, conservar el mismo contexto y registrar el tiempo del
resumen `Verificacion local`, omitidos y pendientes. Repetir sin cambios: los
existentes validos no deben provocar solicitudes ni renovar fechas. Revisar el
motivo de cada descarga inesperada. Cancelar durante verificacion y durante una
transferencia; comprobar que no muestra el total como finalizado y que reanudar
conserva los archivos validos. El limite de operaciones bloqueantes esta en
[pendientes](06-pendientes-y-riesgos.md).

1. Iniciar sin `sgd_service.json` y registrar una URL valida.
2. Iniciar sesion y comprobar oficinas y alcances permitidos.
3. Descargar registros de un periodo y verificar el progreso.
4. Abrir relacionados, exportar Excel y comprobar que solo hay principales.
5. Descargar archivos, cancelar una ejecucion y reanudarla.
6. Limpiar la base y confirmar que se conservan adjuntos y catalogo.
7. Cerrar sesion y confirmar que no se conserva la clave.
