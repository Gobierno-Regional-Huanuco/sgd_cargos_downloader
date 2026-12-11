# Modelo De Datos Local

## Alcance

Cada contexto de salida usa dos bases SQLite independientes:

| Archivo | Entidades | Proposito |
| --- | --- | --- |
| `cargos_sgd.sqlite` | `documents`, `document_relations`, `metadata` | Registro documental, relaciones y contexto sincronizado |
| `descargas_archivos.sqlite` | `file_downloads` | Estado reanudable de adjuntos locales |

El esquema ejecutable vive en [storage.py](../src/cargos_downloader/storage.py).
No hay migraciones separadas: `init_database` y `init_file_catalog` crean y
actualizan el esquema al abrir cada base.

## Diagrama

```mermaid
erDiagram
    DOCUMENTS ||--o{ DOCUMENT_RELATIONS : master_id
    DOCUMENTS ||--o{ DOCUMENT_RELATIONS : related_id
    DOCUMENTS {
        integer iddocumento PK
    }
    DOCUMENT_RELATIONS {
        integer master_id FK
        integer related_id FK
    }
    FILE_DOWNLOADS {
        string relative_path PK
        integer document_id FK
        integer master_id FK
    }
```

`file_downloads` esta en otra base, por lo que sus referencias no son claves
foraneas SQLite. Se materializan al construir tareas desde los documentos y sus
relaciones.

## Diccionario

| Nombre de dominio | Tabla SQLite | Responsabilidad |
| --- | --- | --- |
| `Document` | `documents` | Registro de un documento principal o relacionado recibido del SGD. |
| `DocumentRelation` | `document_relations` | Vínculo lógico entre un documento principal y uno relacionado. |
| `FileDownload` | `file_downloads` | Estado reanudable de cada adjunto descargable. |

### `documents`

Una fila representa un documento principal o relacionado recibido del SGD.
`iddocumento` es la clave primaria dentro de la base del contexto activo.
`period`, `scope` y `depe_id` delimitan consultas y reportes; `relation_kind`
distingue principal de relacionado. `raw_json` conserva el payload recibido para
reconstruir archivos y campos no normalizados. `recipient_offices` conserva sin
reprocesar el texto opcional `oficinas_destinatarias` entregado por el SGD; un
valor nulo, vacio o ausente se guarda como texto vacio para el reporte.
`project_cui`, `procedure_type_id` y `procedure_type_description` conservan los
campos opcionales `cui_proyecto`, `tipo_tramite` y
`tipo_tramite_descripcion`. Solo CUI y la descripcion legible se exportan; el
identificador del tipo de tramite permanece interno.
`origin_group`, `registrant_id` y `classification_issue` (esquema 7) guardan
la clasificacion calculada por `classification.py` desde el payload:
`oficina`, `personal`, `manual`, `pide` o `sin_clasificar`; el ID de quien
registra y, si existe, la causa por la que no pudo clasificarse. Al migrar una
base anterior se completan desde `raw_json`. No hay columna de nombre: al
exportar, el nombre visible se deduce de `signer` de los personales solo
cuando es unico para ese usuario y no se repite en otro; si no, se usa el ID.
`document_number` conserva el correlativo normalizado a seis digitos y
`document_acronyms` conserva `docu_siglas_doc`. El tipo y la fecha ya
normalizados permiten construir la numeracion visible sin modificar el
correlativo usado para cruces con reportes anteriores.

Indices relevantes: reporte por contexto/tipo/fecha/numero, principales por
contexto y relacionados por principal.

### `document_relations`

Representa cada vinculo principal-relacionado. Su clave compuesta es
`period, scope, depe_id, master_id, related_id`; conserva tambien el JSON de la
relacion. Una relacion puede apuntar a un documento que tambien sea principal,
por eso la relacion no se guarda solo como una columna del documento.

### `metadata`

Guarda la version de esquema y la procedencia efectiva del listado: claves
`context.period`, `context.scope`, `context.depe_id`, `context.include_personal`,
`context.include_related`, `context.server_key` y `context.identity_key`.
Las dos ultimas son hashes SHA-256 de URL base normalizada e identidad de login,
no tokens. Los booleanos se guardan como `0`/`1`. No se infiere contexto de la
respuesta HTTP. Las bases anteriores sin estas claves requieren renovar registros.
La primera pagina obtenida correctamente reemplaza documentos y relaciones junto
con sus metadatos en una transaccion; paginas posteriores completan la seleccion.
Una primera solicitud fallida conserva la seleccion anterior. El catalogo de
archivos y los adjuntos permanecen intactos. Otro servidor o identidad conocidos
requieren otra carpeta destino para evitar reutilizar archivos de otra procedencia.

### `file_downloads`

Cada fila representa un destino fisico de un adjunto. `relative_path` es la
clave porque un mismo archivo remoto puede requerirse bajo carpetas de
principales distintos. Conserva `file_id`, `document_id`, `master_id`, nombre,
tipo, tamano esperado, estado, intentos, ultimo error y fechas.

Los estados son `pendiente`, `descargado` y `error`. Un archivo existente con
tamano valido se registra como descargado aunque no se transfiera de nuevo.
Si ya consta como descargado sin error y con fecha, verificarlo no modifica la
fila ni `downloaded_at`. `last_seen_at` se establece al insertar o cambiar los
metadatos del destino; no se renueva por una verificacion sin cambios.
El worker reutiliza una conexion al catalogo. La verificacion confirma cambios
cada 500 destinos y al finalizar o cancelar; cada transferencia terminada
confirma su resultado antes de continuar. No mantiene una transaccion de
escritura abierta durante una descarga HTTP. La base documental permanece en
version 7; el catalogo independiente migra por inspeccion de columnas.

El catalogo agrega `verified_size`, `verified_sha256` y `verification_source`
(`batch_v1` o `individual`). Se completan solo tras una transferencia validada;
no se inventan para archivos historicos. El tamano verificado prevalece sobre
`expected_size` en futuras comprobaciones locales. La identidad por destino,
archivo, documento y principal debe conservarse para reutilizar esos datos; un
cambio de identidad los invalida. El hash se calcula al transferir, no en cada
verificacion masiva. No detecta cambios remotos posteriores sin volver a consultar
el contenido. La migracion agrega columnas sin borrar estados ni archivos.
Si la ruta calculada de un adjunto cambia, por ejemplo al ubicarlo en
`_EXTERNOS` o `_PERSONALES`, la fila con el mismo `file_id`, `document_id` y
`master_id` cambia su `relative_path` cuando el archivo se mueve localmente.

## Integridad Y Retencion

- Los lotes con errores por elemento conservan el `manifest.json` original,
  solo despues de validar el paquete, en
  `diagnosticos/lotes/{fecha-UTC-identificador-unico}/` junto al ejecutable o,
  en desarrollo, en el directorio de trabajo (raiz del proyecto al usar
  `run_dev.ps1`). Queda separado de las descargas y carpetas de usuarios.
  `solicitud.json` guarda fecha UTC, contexto e items enviados y el
  Reg. SGD y expediente locales correlacionados por `request_id`. No agrega
  token, credenciales, URL, cabeceras ni adjuntos. El manifiesto contiene los
  metadatos recibidos del servidor; revisar ambos JSON antes de compartirlos.
  No se guardan lotes totalmente exitosos, ZIP invalidos ni respuestas HTTP sin
  manifiesto. No hay borrado automatico: el operador puede eliminar estas
  carpetas de diagnostico cuando termine la investigacion, sin afectar SQLite
  ni los adjuntos. Cada intento genera una carpeta distinta.
- La aplicacion no guarda claves ni tokens en SQLite.
- `Limpiar base` elimina solo `cargos_sgd.sqlite`; conserva adjuntos y
  `descargas_archivos.sqlite`.
- `Cambiar usuario` elimina las bases documentales del usuario actual; los
  archivos fisicos no se eliminan automaticamente.
- Las relaciones y datos remotos son una copia local; el SGD es la fuente
  autoritativa.

## Verificacion

Ejecutar la compilacion y las pruebas descritas en
[procedimientos.md](procedimientos.md) y realizar una sincronizacion de prueba.
La migracion desde un esquema anterior y el completado de columnas desde
`raw_json` estan cubiertos por `tests/test_recipient_offices.py`; la
reubicacion de adjuntos en el catalogo, por `tests/test_external_documents.py`.
Las claves y la cardinalidad fisica se verifican leyendo las sentencias
`CREATE TABLE` de `storage.py`.
