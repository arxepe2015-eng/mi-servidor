# Arxechat 2.0 — Con ArxBot integrado

## Estructura
```
dos.cero/
├── app.py              # Servidor principal (Flask + SocketIO)
├── arxbot.py           # Módulo del chatbot (APIs por usuario en BD)
├── requirements.txt    # Dependencias
├── .python-version     # Python 3.13.5
├── templantes/
│   └── index.html      # Template base (el HTML real está en app.py:HTML_LAYOUT)
```

## Características nuevas en 2.0

### 🤖 ArxBot (Chatbot estilo Meta AI WhatsApp)
- **Botón en la sidebar** (abajo a la derecha, junto a contactos)
- **Modal completo** con header mostrando nombre "Arxechat", modelo actual y nivel de esfuerzo
- **APIs por usuario** guardadas en base de datos (tabla `arxbot_apis`)
  - Cada usuario configura sus propias APIs (NVIDIA, OpenRouter)
  - Máximo 3 APIs por proveedor por usuario
  - Se guardan en BD (Neon via `DATABASE_URL`), no en variables de entorno ni archivos
- **3 Tiers de modelos** (auto-clasificados por capacidad):
  - Tier 1 🔥 — Modelos top (esfuerzo HIGH)
  - Tier 2 ⚡ — Equilibrados (esfuerzo MEDIUM)
  - Tier 3 🛡️ — Fallback (esfuerzo LOW)
- **Fallback automático**: agota tier 1 → pasa a tier 2 → tier 3
- **Memoria persistente** en BD con límite configurable de palabras
- **Reacciones** usuario ↔ bot (emojis)
- **Generación de archivos** (base64 download)
- **Panel de configuración** (⚙️ en el modal): APIs, límite palabras, auto-reacciones, limpiar historial

## Instalación
```bash
cd dos.cero
pip install -r requirements.txt
export DATABASE_URL="postgresql://user:pass@ep-xxx.us-east-1.aws.neon.tech/dbname"
export VAPID_PUBLIC_KEY="..."
export VAPID_PRIVATE_KEY="..."
export VAPID_SUBJECT="mailto:admin@tudominio.com"
python app.py
```

## Variables de entorno necesarias
- `DATABASE_URL` — PostgreSQL connection string (Neon)
- `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` — Para push notifications
- `VAPID_SUBJECT` — Contacto admin (mailto: o https://)

## Tablas de BD creadas automáticamente al arrancar
- `arxbot_apis` — APIs por usuario
- `arxbot_config` — Configuración por usuario
- `arxbot_history` — Historial de chat por usuario
- `arxbot_reactions` — Reacciones por usuario
- `arxbot_model_usage` — Stats de uso de modelos

## Uso
1. Inicia sesión en Arxechat
2. Verás el botón **🤖 Arxechat** abajo en la lista de contactos
3. Haz clic → se abre el modal del chatbot
4. Pulsa ⚙️ → "Añadir API" → pon tu key de NVIDIA u OpenRouter
5. El bot descubre automáticamente modelos gratuitos y los organiza en tiers
6. ¡Chatea! El bot usa fallback automático si se agota la cuota