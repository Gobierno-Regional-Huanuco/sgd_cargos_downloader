# Contrato HTTP Externo Consumido

## Alcance

La aplicacion no expone endpoints HTTP. Este documento registra el contrato
externo del SGD que consume `SgdApiClient`; la autoridad de rutas, permisos,
payloads y almacenamiento remoto pertenece al backend SGD.

La URL base proviene de `sgd_service.json`. El cliente usa JSON, `Accept:
application/json` y `Authorization: Bearer` despues del login. No se conserva
el token en disco.

## Operaciones Consumidas

| Metodo | Ruta | Acceso | Tipo | Propietario | Proposito |
| --- | --- | --- | --- | --- | --- |
| POST | `/api/cargos/login` | Credenciales | accion | SGD | Obtener token temporal y datos del usuario |
| POST | `/api/cargos/logout` | Bearer | accion | SGD | Revocar el token actual |
| GET | `/api/cargos/me` | Bearer | proyeccion | SGD | Consultar identidad y permisos |
| GET | `/api/cargos/oficinas` | Bearer | proyeccion | SGD | Listar oficinas autorizadas |
| GET | `/api/cargos/documentos` | Bearer | consulta | SGD | Listar documentos del contexto paginado |
| POST | `/api/cargos/documentos/relacionados/batch` | Bearer | consulta | SGD | Obtener relacionados de un lote de principales |
| GET | `/api/cargos/archivos/{file_id}/download` | Bearer | consulta | SGD | Descargar un adjunto autorizado por streaming |
| GET | `/api/cargos/archivos/download/batch` | Bearer | consulta | SGD | Negociar capacidades de lotes v1 |
| POST | `/api/cargos/archivos/download/batch` | Bearer | consulta | SGD | Recibir ZIP de adjuntos autorizados por elemento |

La aplicacion no es autoridad canonica de ninguna de estas rutas y no emite
mutaciones de documentos. Login y logout son acciones porque no representan un
recurso local gestionado por esta aplicacion.

## Reglas De Consumo

- Los documentos se consultan por periodo mediante `fecha_desde` y
  `fecha_hasta`, con `include_files=1`.
- Cada documento puede incluir `oficinas_destinatarias`, texto ya consolidado
  por el SGD con las oficinas derivadas directamente desde la operacion inicial
  de registro, sin incluir derivaciones posteriores, sin duplicados y ordenadas
  alfabeticamente. Puede ser `null` o no estar presente durante la compatibilidad
  con versiones anteriores; ambos casos representan una celda vacia y no
  excluyen el documento.
- Cada documento puede incluir `cui_proyecto`, `tipo_tramite` y
  `tipo_tramite_descripcion`. Los tres campos son opcionales durante la
  compatibilidad con versiones anteriores. El reporte muestra `cui_proyecto`
  como CUI y `tipo_tramite_descripcion` como Tipo de trámite; `tipo_tramite` se
  conserva solo como identificador interno. Valores nulos, vacios o ausentes
  dejan la celda correspondiente vacia y no excluyen el documento; un CUI cero
  tampoco se presenta.
- La clasificacion de origen usa `docu_origen`, `docu_tipo` y
  `docu_idusuario`. Un origen `1` con tipo `0` identifica un documento de
  oficina; un origen `1` con tipo `1`, uno personal; los origenes `2` y `3`
  corresponden a documentos manuales/externos e interoperabilidad/PIDE. Los
  documentos con origen `1` y `docu_tipo` explicitamente `null` se consideran
  de oficina porque `0` es el valor predeterminado de ese campo; un campo
  ausente, vacio o invalido no activa este respaldo. En todos los origenes
  `docu_idusuario` identifica a quien registra; mientras el backend actualizado
  se despliega, el consumidor usa temporalmente `oper_idusuario` solo cuando
  `docu_idusuario` esta ausente o es `null`. El SGD no entrega el nombre de
  quien registra: el consumidor solo lo deduce de `docu_firma` de los
  personales de ese usuario cuando no hay ambiguedad y, si no, presenta solo el
  ID. Un listado oficial de usuarios lo reemplazaria. Si no puede determinarse la
  clasificacion o falta el usuario de un documento personal, el documento se
  exporta como `Sin clasificar` y se informa; no se excluye. El listado de
  `scope=oficina` devuelve los externos registrados en la oficina; una oficina
  que no registra externos no recibe ninguno.
- Los documentos principales y relacionados incluyen `docu_numero_doc`,
  `docu_fecha_doc`, `docu_siglas_doc` y `tdoc_descripcion`. El consumidor usa
  estos campos para presentar la numeracion compuesta; `docu_siglas_doc` puede
  ser nulo y, en ese caso, se conserva la numeracion correlativa sin inventar
  siglas.
- Los relacionados se consultan por lotes de IDs, paginados. Cada fila debe
  incluir `master_id`; `meta.related_total` representa el total del lote y no
  solo la pagina.
- Cuando el alcance oficina incluye documentos personales, el consumidor
  propaga `include_personal=1` al listado, al lote de relacionados y a la
  descarga de archivos para conservar el mismo contexto de autorizacion.
  El contexto se toma de la solicitud del listado y se valida contra su copia
  local antes de descargar. Los GET envian `include_personal=0/1` explicitamente;
  relacionados por lote lo envian como booleano JSON de nivel superior y la
  descarga por lote dentro de `context`. No se agrega periodo a las descargas.
  El cliente no consume `download_url` ni consulta un endpoint adicional para
  listar archivos: usa `files` del listado y construye la ruta canonica por
  `file_id`. Si una URL del catalogo declara un contexto o master contradictorio,
  aparta la tarea y pide renovar registros. Una omision de parametros en esa URL
  no modifica el contexto guardado; no se siguen URLs remotas con credenciales.
- La descarga de un relacionado incluye `master_id` para que el SGD valide el
  acceso al principal.
- Las consultas e individuales reintentan `429`. Un `404` al descargar puede indicar que
  el archivo no esta disponible en el storage del backend.
- La verificacion de adjuntos existentes es exclusivamente local. El cliente
  HTTP se crea solo si quedan destinos faltantes o con tamano distinto.
- Durante descargas se notifican bytes recibidos y espera restante de `429`.
  Esta espera comprueba cancelacion cada 0,1 segundos; el streaming la comprueba
  entre bloques. La descarga individual sigue usando el timeout de 120 segundos
  del worker (no es un plazo total de descarga). Se cierra la respuesta al salir
  y la sesion al terminar la cola. El GET individual conserva ruta y permisos.

El detalle de los campos remotos no se duplica aqui porque el contrato fuente
vive en el SGD. La representacion local y sus relaciones estan documentadas en
[modelo-datos.md](modelo-datos.md).

## Lotes v1

El cliente negocia capacidades solo cuando quedan pendientes. Exige version y
cabecera `X-Cargo-Batch-Version: 1`, `available` booleano y limites positivos.
Usa hasta `min(10, max_files)` elementos, sin concurrencia. `available=false`
permite descarga individual; 404/405 requiere confirmar `/me` correctamente.
401/403, 429, 5xx o version desconocida no se interpretan como servidor antiguo.
El detalle de acciones registra el HTTP de capacidades, compatibilidad de la
cabecera de version, available, limites validos y motivo de alternativa individual.
Para 404/405 registra ademas el resultado de la comprobacion de /me. No imprime
tokens, JSON completo ni datos de identidad de /me; las sugerencias de diagnostico
no confirman por si solas un problema de despliegue o de ZipArchive.

El POST envia `context: {scope, depe_id, include_personal}` e `items` ordenados
con `request_id`, `file_id`, `master_id` (null si no corresponde). La correlacion
es por elemento, nunca por file_id solamente. Accept acepta ZIP/JSON y
Accept-Encoding solicita identity. El servidor sigue siendo autoridad de permisos.
Los request_id son unicos durante cada ejecucion, incluidos lotes divididos y
reintentos. El detalle correlaciona los errores por request_id, archivo, documento
y principal, distinguiendolos de tareas apartadas antes de enviar una solicitud.

Un 200 debe ser application/zip, version 1 y Content-Length valido. El cliente
limita el ZIP al menor entre max_archive_bytes y 512 MiB; el contenido al menor
entre max_bytes y 512 MiB. No admite codificacion externa. El manifiesto unico
esta limitado a 1 MiB y debe coincidir con contexto, indices, IDs, conteos y suma
de tamanos. Solo acepta manifest.json y las entradas files/0000.bin, etc., de
los exitos; rechaza duplicados, extras, enlaces y cifrado. Valida CRC, SHA-256 y
size_bytes de todos los exitos antes de instalar archivos. No usa extractall.

declared_size_bytes/file_size es historico. size_bytes y sha256 validan el lote;
Content-Length valida el ZIP completo. En GET individual se valida Content-Length
cuando existe y se calcula un hash local, sin compararlo con file_size historico.

Los errores individuales not_found_or_forbidden y file_missing se registran;
read_error se reintenta una vez, conservando exitos. Un 413 batch_too_large divide
el lote; con un solo elemento usa GET individual. Otros errores globales detienen
la cola. Lotes realizan hasta tres intentos ante 429, 500/502/503/504 o fallo de
red, con Retry-After y jitter o espera progresiva; no reintentan 401/403/422.
Los reintentos no recuperan trabajos anteriores y consumen nueva cuota.

Entre lotes se espera segun requests_per_minute y bytes_per_minute anunciados;
otra sesion del usuario aun puede causar 429. La espera es cancelable. El timeout
de conexion es 30 s y el de lectura es prepare_seconds + send_seconds + 30,
limitado localmente a 600 s. No es un plazo total ni permite interrumpir una
llamada bloqueada. No hay soporte Range ni cancelacion remota explicita.

El ZIP y archivos preparados usan temporales locales, limpiados al salir. Cada
destino se reemplaza atomicamente desde un temporal en su propia carpeta, y se
confirma en el catalogo individualmente. Cancelar conserva los ya incorporados.
