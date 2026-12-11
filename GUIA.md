# Guía de instalación (español)

Tu secretario personal en Telegram, con Claude. Vas a juntar 4 claves y pegarlas en Railway.
Guardalas como contraseñas: nunca van en el código ni en GitHub.

Tiempo total: unos 40 minutos. Costo: Railway unos USD 5/mes + el uso de Claude (pocos dólares
al mes con Haiku).

---

## Paso 1: Crear el bot de Telegram (2 min)

1. En Telegram abrí un chat con **@BotFather**.
2. Mandale `/newbot`, elegí un nombre (por ejemplo *Secretario*) y un usuario que termine en `bot`.
3. Te da un **token** tipo `123456:ABC-xyz…`. Ese es tu `TELEGRAM_BOT_TOKEN`.

## Paso 2: Clave de Claude (5 min)

1. Entrá a **platform.claude.com** (es aparte de tu suscripción de Claude).
2. **Billing** → cargá crédito (USD 5–10 para empezar) y poné un límite mensual.
3. **API Keys → Create Key**. Esa es tu `ANTHROPIC_API_KEY`.

## Paso 3: Permiso para Google Calendar (15 min)

1. Entrá a **console.cloud.google.com** → arriba, *Nuevo proyecto* → nombre "Secretario".
2. **APIs y servicios → Biblioteca**: habilitá **Google Calendar API**, **Gmail API** y **Google Drive API**.
3. **APIs y servicios → Pantalla de consentimiento de OAuth** (puede llamarse *Google Auth Platform*):
   - Tipo de usuario: **Externo**. Nombre: "Secretario". Tu mail en soporte y contacto.
   - En **Público / Usuarios de prueba**, agregá tu Gmail.
   - Tocá **Publicar app** (estado *En producción*).
     ⚠️ **No te saltees esto**: si queda en "Prueba", Google desconecta el secretario cada 7 días.
     No hace falta verificación para uso personal.
4. **APIs y servicios → Credenciales → Crear credenciales → ID de cliente de OAuth**:
   - Tipo: **App de escritorio** → Crear.
   - El **ID de cliente** es tu `GOOGLE_CLIENT_ID` y el **Secreto** es tu `GOOGLE_CLIENT_SECRET`.

## Paso 4: Subirlo a Railway (10 min)

1. En **railway.com**: **New Project → Deploy from GitHub repo** → elegí **Cosacomarcoux/personal-assistant**.
2. Abrí el servicio → **Variables** → **Raw Editor** y pegá esto, completando tus claves:

```
ANTHROPIC_API_KEY=tu-clave-de-claude
TELEGRAM_BOT_TOKEN=tu-token-de-telegram
GOOGLE_CLIENT_ID=tu-client-id
GOOGLE_CLIENT_SECRET=tu-client-secret
TIMEZONE=America/Argentina/Buenos_Aires
OWNER_NAME=Roberto
ASSISTANT_NAME=Secretario
BRIEFING_TIME=07:00
MODEL=claude-haiku-5-5
ENABLED_SKILLS=google,tasks,people,admin,content,research,writing,ideas
CURRENCY=ARS
DATA_DIR=/data
```

3. **Disco para que no se olvide nada**: clic derecho en el servicio → **Attach Volume** → ruta `/data`.
   (Sin esto, cada deploy borra tareas, cumpleaños y la conexión con Google.)
4. Esperá a que el deploy quede en verde.

## Paso 5: Que solo te responda a vos (3 min)

1. En Telegram, mandale cualquier mensaje a tu bot. Te responde con **tu ID de Telegram**.
2. En Railway → Variables agregá `OWNER_TELEGRAM_ID=ese-número`. Railway reinicia solo.
3. Mandale `/connect_google` y seguí los 3 pasos que te indica.
4. Probá: *"¿Qué tengo hoy en el calendario?"* o `/briefing`.

---

## Para empezar a usarlo

Mandale cosas así:

- *"El cumple de Sofi es el 14 de marzo, agendalo todos los años"* → evento anual en Google Calendar
  con aviso de Google al celu (te pide ✅ antes de crearlo).
- *"Todos los 5 a las 9 recordame pagar los sueldos"* → recordatorio mensual por Telegram.
- *"Mi hermana Daniela cumple el 2 de agosto, le gustan las plantas"* → la guarda en tus contactos
  con ideas de regalo; aparece en el resumen de la mañana una semana antes.
- *"Armame un guion de 60 segundos para un reel sobre…"*
- *"Gasté 15.000 en el súper"*

Cada mañana a las 7:00 te manda el resumen del día.

## Tu panel (/panel)

Un panel con el cielo de Santiago del Estero según la hora y el clima: lo que hay para resolver,
tu agenda, pendientes, cumpleaños, gastos, el correo ordenado, los envíos y tus proyectos.

1. Si todavía no lo hiciste: Railway → tu servicio → **Settings → Networking → Generate Domain**
   (puerto `8080`).
2. Mandale `/panel` a Jarvis, o tocá el botón **🏠 Inicio** al lado de donde escribís.

Qué hace solo:
- Cada 30 minutos lee el correo de la última semana y lo separa en Importantes, Envíos,
  Promociones, Spam y Otros. Las promociones y el spam los archivás con un toque (no se borran).
- Con los mails de envíos arma la línea de seguimiento y te avisa por Telegram cuando llega.
- Unas semanas antes de cada cumpleaños te propone recordarte el regalo 5 días antes.
- Proyectos: pedile *"armá un proyecto para la despedida del gimnasio"* y te arma invitados,
  compras y encargos para tachar.

### Usarlo como app en el iPhone (sin Telegram)

1. Mandale `/panel` a Jarvis y tocá **🌐 Abrir en el navegador**.
2. Si se abre dentro de Telegram, tocá el ícono de la brújula para abrirlo en **Safari**.
3. En Safari: botón **Compartir** → **Agregar a pantalla de inicio** → **Agregar**.

Queda un ícono de Jarvis que abre a pantalla completa. Adentro tenés el chat (ícono del globito
arriba a la derecha): la misma charla que en Telegram, y las aprobaciones con sus botones. El acceso se renueva solo cada vez que la abrís; si
pasan 30 días sin abrirla, repetí estos pasos. No compartas ese link.

Las notificaciones (resumen de la mañana, recordatorios, envíos) siguen llegando por Telegram.

Opcional: `WEATHER_PLACE`, `WEATHER_LAT` y `WEATHER_LON` si querés el clima de otra ciudad.

### Cumpleaños de las jugadoras (sistema HockeyVivo)

El panel muestra quién cumple en las próximas 2 semanas, leído del sistema del gimnasio.
Se activa con una misma clave en los dos servicios de Railway:

1. En el servicio del **sistema HockeyVivo** → Variables → `JARVIS_KEY` = tu clave.
2. En el servicio de **Jarvis** → Variables → `HOCKEYVIVO_KEY` = la misma clave.

Jarvis solo recibe nombre, día y edad (nunca teléfonos) y relee la lista cada 6 horas.
Si el sistema está en otra dirección, poné `HOCKEYVIVO_URL` en Jarvis.

### Leonas y Leones

El panel muestra los próximos partidos de las dos selecciones: rival, día y hora (hora argentina),
torneo, dónde se juega y por qué canal se ve. Viene prendido.

- La lista de la temporada está en `assistant/selecciones.json` (revisada a mano).
- Una vez por día Jarvis la busca en internet y corrige horarios, TV o partidos nuevos
  (una consulta corta a Claude con búsqueda web). Para apagar esa búsqueda: `SELECCIONES_BUSCAR=off`.
- Para sacar la tarjeta del panel: `SELECCIONES=off`.

## Seguridad

- Mandar mails, archivar y crear o borrar eventos **siempre** te pide ✅ Aprobar / ❌ Rechazar.
- Solo te responde a vos (tu `OWNER_TELEGRAM_ID`).
- El botón "Abrir en el navegador" de `/panel` da un link que sirve 30 días: **no lo compartas**.

## Si algo falla

- **No contesta**: Railway → Deployments → Logs. "Missing settings" = falta una variable.
- **"Google is not connected"**: mandá `/connect_google`. Si pasa cada semana, falta *Publicar app* (Paso 3.3).
- **Se olvidó todo después de un deploy**: falta el disco en `/data` (Paso 4.3).
- **Querés que piense mejor**: cambiá `MODEL=claude-sonnet-5-5` (cuesta más).

> Los audios están apagados. Si algún día los querés, se prenden con `VOICE=on` y una `OPENAI_API_KEY` en Railway.

## Cuánto cuesta y cómo mantenerlo barato

- **Railway**: unos USD 5 por mes (plan Hobby). En **Usage** ves cuánto usa Jarvis.
- **Claude**: lo ves en platform.claude.com → **Usage**. Lo que más pesa es el modelo de `MODEL`:
  - `claude-haiku-5-5`: el más barato, pocos centavos por día.
  - `claude-sonnet-5-5`: piensa mejor, cuesta unas 20 veces más.
- Ordenar los mails, el resumen de la mañana y el semanal usan siempre `LIGHT_MODEL`
  (por defecto `claude-haiku-5-5`), aunque el chat use otro modelo.
- `EFFORT=low` hace que piense menos antes de contestar (más barato); `medium` es el normal.
- Cada función de `ENABLED_SKILLS` agrega texto a cada mensaje: dejá solo las que usás.
- Buscar en internet cuesta más que una respuesta común: como mucho hace 3 búsquedas por pregunta.
