# Arxechat en Vercel (rama de prueba)

Esta rama adapta Arxechat para probarlo en Vercel sin tocar la versión de Render ni la base de datos Neon.

## Despliegue de prueba

1. En Vercel, importa el repositorio `mi-servidor`.
2. Elige la rama `vercel-prueba` para el despliegue de prueba.
3. En **Settings → Environment Variables**, añade las mismas variables que usa Render:
   - `DATABASE_URL` (la URL de Neon; no pegarla en chats ni en GitHub)
   - `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` y `VAPID_SUBJECT` si se quieren notificaciones push
   - `SECRET_KEY` opcional
4. Despliega y abre la URL de prueba de Vercel.
5. Comprueba: iniciar sesión con una cuenta antigua, ver los chats, enviar un mensaje entre dos dispositivos y esperar más de 5 minutos para ver que el chat reconecta solo.

## Notas

- El cliente Socket.IO usa solo WebSocket y reconecta automáticamente, porque Vercel corta cada conexión al llegar al límite de duración de la función (300 s en Hobby).
- Las migraciones pesadas de arranque no se lanzan en Vercel; ya están aplicadas en Neon.
- Render sigue siendo la versión principal hasta que esta prueba funcione bien.
