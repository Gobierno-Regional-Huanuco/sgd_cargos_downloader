# Historial de cambios

Este proyecto sigue [Versionado Semantico](https://semver.org/lang/es/).

## 0.5.0-rc.1 - 2026-12-21

- Permite consultar y exportar registros de periodos desde 2015, un ano por vez.
- Limita la descarga de archivos adjuntos a periodos desde 2023, tanto en la
  interfaz como en el proceso de descarga, sin borrar adjuntos anteriores.
- Mantiene el contrato HTTP y el esquema SQLite existentes; la disponibilidad
  real de registros historicos depende de los datos y permisos del SGD.

## 0.4.0-rc.1 - 2026-12-11

- Conserva el contexto efectivo del listado (personales, oficina, servidor e
  identidad) y evita descargar una seleccion antigua con opciones diferentes.
- Renueva principales y relaciones; aparta principales personales incompatibles
  sin descartar relacionados personales autorizables bajo un principal valido.
- Envia personales explicitamente en GET y como booleano en JSON, con opciones
  inmutables y correlacion de errores por request_id.
- Muestra Reg. SGD, expediente, etiquetas y colores en el detalle; aclara cuando
  un archivo falta localmente. Ventana inicial ampliada a 1100 por 800 pixeles.
- Conserva manifiestos de lotes con errores y su solicitud en `diagnosticos/lotes`
  junto a la aplicacion, fuera de las carpetas de descargas.

### Actualizacion a 0.4.0-rc.1

- Conservar `sgd_service.json`, adjuntos y bases locales al reemplazar el exe.
- Las bases anteriores carecen de procedencia completa: ejecutar **Descargar
  registros** con la opcion de personales deseada antes de **Descargar archivos**.
  Hasta renovarlas, la vista previa y la descarga quedan deshabilitadas; los
  registros anteriores no se borran al iniciar sesion.
- Otro servidor o identidad conocidos requieren una carpeta destino distinta.
- No requiere cambios del servidor. La autorizacion remota sigue vigente y los
  errores individuales restantes requieren diagnostico; no se amplian permisos.
- Validado con 58 pruebas locales y transporte simulado. La cancelacion de una
  llamada bloqueada sigue esperando su retorno o timeout.

## 0.3.0-rc.1 - 2026-12-01

Version candidata con descargas por lotes v1 y reanudacion local optimizada.

### Agregado en 0.3.0-rc.1

- Descargas secuenciales de hasta 10 archivos por ZIP, con validacion de
  manifiesto, contexto, CRC, tamano real y SHA-256 antes de incorporar archivos.
- Deteccion de capacidades con diagnostico visible y alternativa individual
  para servidores sin soporte o archivos que superan el limite de un lote.
- Division de paquetes grandes, reintentos limitados y esperas segun cuotas.

### Corregido en 0.3.0-rc.1

- Los archivos ya validos se verifican localmente sin solicitudes HTTP,
  reutilizando SQLite y agrupando escrituras y mensajes de omitidos.
- El tamano historico file_size ya no rechaza transferencias correctas. El
  catalogo conserva tamano verificado, hash y procedencia para evitar repeticiones.
- El progreso informa fases, bytes y esperas; cancelar conserva el avance real
  y no presenta una descarga incompleta como finalizada.

### Compatibilidad y limites

- La migracion del catalogo agrega columnas sin borrar archivos ni estados.
  Se conservan destinos, organizacion por usuario y descarga individual.
- No hay reanudacion parcial de ZIP ni cancelacion inmediata de llamadas
  bloqueadas. Los limites del servidor siguen aplicando.
- Prueba real de lotes confirmada por el operador antes de publicar la candidata.
- Al actualizar, conservar sgd_service.json y los datos locales; reemplazar
  el ejecutable. No restaurar una base antigua sobre la base migrada.

## 0.2.0-rc.1 - 2026-11-03

Segunda version candidata: reporte unico filtrable por origen y usuario, y
adjuntos organizados por usuario.

### Cambiado

- La exportacion genera un unico libro por contexto, con hoja `EXTERNOS` y
  columnas `Origen` y `Registrado por` filtrables en todas las hojas. Se
  retiran los libros separados de manuales/externos y personales por usuario.
- Los documentos con clasificacion invalida se exportan como `Sin clasificar`
  con aviso, en lugar de bloquear la exportacion.
- Los adjuntos personales y externos se guardan en `_PERSONALES` y
  `_EXTERNOS` por usuario; los ya descargados se reubican sin volver a bajarse.
- Esquema SQLite 7: columnas de clasificacion completadas desde el JSON local.
- `Registrado por` muestra el nombre solo cuando se deduce sin duda de los
  documentos personales; en otro caso muestra solo el ID.

### Corregido

- El titulo del Excel se combina en todo el ancho de la tabla.
- Los numeros no numericos ya no se rellenan con ceros en carpetas y usan el
  rango `SIN NUMERO`; los externos sin siglas agregan su Reg. SGD.

### Compatibilidad

- Al abrir una base local con esta version se migra al esquema 7. Para volver
  a `0.1.0-rc.1` basta restaurar el ejecutable anterior; si despues se regresa
  a esta version, usar `Limpiar base` y volver a descargar los registros para
  reclasificar lo sincronizado con la version anterior.

## 0.1.0-rc.1 - 2026-10-22

Primera version candidata para validacion interna y exposicion controlada.

### Agregado

- Descarga local de documentos principales, relacionados y archivos del SGD.
- Exportacion Excel separada para oficina, manuales/externos y documentos
  personales por usuario.
- Oficinas destinatarias, CUI, tipo de tramite, numeracion documental completa,
  correlativo y registro SGD en los reportes.
- Diagnosticos detallados para documentos con datos de clasificacion invalidos.
- Version visible en la aplicacion y metadatos del ejecutable Windows.
- Paquete ZIP versionado y checksum SHA-256 para cada release Windows.
