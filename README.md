# 🐋 Polymarket Whale Bot

Bot de **copy trading** para Polymarket: replicar las operaciones de wallets con P&L positivo, escalando cada copia al 10–20 % del tamaño original.

> **Este README**: estado real del proyecto, **resultado del análisis forense** y por qué no se llegó a Fase 2.
> Las secciones técnicas originales siguen más abajo, marcadas como históricas/canceladas.

---

## 🛑 Estado: proyecto cerrado (2026-11-26)

El copy trading **no se implementó** y el proyecto se cierra. El código de monitoreo queda como referencia y el análisis forense de wallets (`scripts/analyze_wallet.py`) queda funcional.

| Fase | Estado |
|---|---|
| Fase 1 — monitoreo de ballenas | ✅ Estructura completa (el monitor ya no funciona, ver aviso) |
| Análisis forense de wallets (mercados cripto Up/Down) | ✅ Completo |
| Fase 2 — copy trading | ❌ Cancelada |
| Fase 3 — producción | ❌ Cancelada |

### ⚠️ Aviso: Polymarket retiró la Data API v1

`GET https://data-api.polymarket.com/trades` devuelve **HTTP 410** (`"Data API v1 has been retired"`). La v2 vive en `/v2/trades`, devuelve las filas envueltas en `{"data", "pagination"}` con claves snake_case y pagina **solo por cursor** (`offset` devuelve 400).

- El monitor original (`scripts/whale_watcher.py` → `get_user_trades`) **NO funciona** sin migrar a `/v2/trades`.
- Solo `scripts/analyze_wallet.py` (vía `get_user_trades_page`) está migrado.

### Por qué copy trading no aplica a mercados cortos

- **La ventaja de estas wallets está en la ejecución maker, no en la selección.** Lo que se copia (qué lado, qué mercado) no es lo que genera el resultado.
- **Copiar después significa comprar como taker** y heredar la selección adversa: llegas cuando el precio ya se movió, contra quien sí tiene la información.
- **Polling de 60 s es inútil en ventanas de 5 min**: para cuando se detecta el trade, una parte grande de la ventana ya pasó.

### Resultados del análisis forense

Brutos, **sin comisiones** (la Data API no las expone en las filas de trades).

| Métrica | x-MoneyForWhiskas | antsaslyku |
|---|---|---|
| Cobertura | 75 h, 885 mercados BTC 5m | 15 días, 7,536 mercados BTC/ETH/SOL/XRP 5m/15m |
| Mercados two-sided | 94 % | 23 % |
| Coste por par (ponderado) | 0.9594 (4.06¢ de edge bruto) | — |
| Pares con coste ≥ $1 | 32 % | — |
| Residual en el lado ganador | 36.9 % | — |
| Ticket medio | — | $4.84 |
| PnL bruto | **$2,462** = pares +$3,829 / residual −$1,366 | **$2,328**, del que pares +$2,184 |
| Taker (% del volumen) | 38 % | 52 % |

### Limitaciones

1. **Muestra corta**: 75 h y 15 días, limitada por el tope de 20,000 fills por descarga.
2. **Comisiones no incluidas**: todo el PnL es bruto.
3. **~20 % de mercados sin resolver vía Gamma** — pendiente de diagnóstico; esos mercados no entran en PnL ni calibración.
4. **La agrupación de fills en "decisiones" es aproximada**: la API pública no expone id de orden; se agrupa por (mercado, outcome, lado, tx).

### Cómo ejecutar el análisis

```bash
source venv/bin/activate
export PYTHONPATH=.
pytest                                                   # deben pasar todos
python scripts/analyze_wallet.py 0x<address> --maker-split --max-fills 20000
# o por usuario (best-effort vía gamma public-search):
python scripts/analyze_wallet.py @<usuario> --maker-split --max-fills 20000
# reanalizar sin red (salvo resolución en Gamma):
python scripts/analyze_wallet.py --from-raw data/forensics/<label>/raw_trades.json
```

Salida en `data/forensics/<label>/` (ignorado por git): `raw_trades.json`, `markets.csv`, `calibration.csv`, `summary.json`. Solo lectura: no usa `.env`, claves ni órdenes.

---

## 📚 Lecciones aprendidas

1. **En mercados cortos, lo copiable no es lo rentable.** El resultado viene de cómo se ejecuta (maker, coste por par), no de qué se elige.
2. **Validar con datos antes de construir infraestructura** — el mismo principio que cerró el proyecto hermano `bot-trading-cinco-minutos`.
3. **Las APIs públicas cambian sin aviso**: la retirada de la v1 rompió el monitor sin que hubiera cambiado una línea del repo.

---

> ⬇️ **Lo que sigue es la documentación técnica original (histórica).** Las promesas de rendimiento se eliminaron; las secciones de Fase 2/3 están canceladas.

## 🎯 Estrategia original: Whale Watching

**Copiar trades de los 12 mejores traders de Polymarket** (no implementado)

- 12 ballenas con P&L positivo en el leaderboard
- Seguimiento de sus trades (stub; ver aviso de API v1)
- Position sizing (10-20% del trade de la ballena) — no implementado
- Filtros de riesgo multi-nivel — no implementado
- Paper Trading para validación — no implementado

[📖 Ver documentación técnica →](WHALE_WATCHING_README.md)

---

## 📋 Requisitos

- Python 3.9+
- Cuenta en Polymarket (solo necesaria para Fase 2 - copy trading)
- USDC en Polygon (solo para trading real, no para monitoreo)

---

## 🚀 Quick Start

### 1. Clonar e instalar

```bash
git clone https://github.com/alebeta06/polymarket-whale-bot.git
cd polymarket-whale-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Ejecutar el monitor (⚠️ no funciona: Data API v1 retirada)

```bash
export PYTHONPATH=.
python scripts/whale_watcher.py
```

El bot:

- ✅ Monitorea 12 ballenas con P&L positivo verificado
- ✅ Poll cada 60 segundos (configurable)
- ✅ Guarda estadísticas en database SQLite (`data/whales.db`)
- ✅ No requiere API keys (solo monitoreo)

### 3. Ver estadísticas

```bash
python scripts/view_whales.py
```

---

## 📁 Estructura del Proyecto

```
polymarket-whale-bot/
├── src/
│   ├── whale_watching/      # 🐋 Módulo principal
│   │   ├── database.py      #   - SQLite database manager
│   │   ├── individual_monitor.py  #   - Monitor de ballenas
│   │   ├── seed_whales.py   #   - 12 ballenas verificadas
│   │   ├── models.py        #   - Modelos Pydantic
│   │   └── data_api.py      #   - Cliente Data API
│   ├── config.py            # Configuración general
│   └── utils/               # Utilidades
├── scripts/
│   ├── whale_watcher.py     # 🎯 Script principal
│   ├── view_whales.py       # Ver estadísticas
│   └── scrape_leaderboard.py  # Scraper (one-time use)
├── data/
│   └── whales.db            # Database SQLite
├── requirements.txt
├── .env.example
└── README.md
```

---

## 🐋 Las 12 Ballenas Monitoreadas

### 🏆 Consistentes (Top Mes + Semana):

```
1. 0x006cc834cc092684f1b56626e23bedb3835c16ea
2. 0x6a72f61820b26b1fe4d956e17b6dc2a1ea3033ee
3. 0xe90bec87d9ef430f27f9dcfe72c34b76967d5da2
4. 0xdb27bf2ac5d428a9c63dbc914611036855a6c56e
5. 0x1bc0d88ca86b9049cf05d642e634836d5ddf4429
6. 0xdc876e6873772d38716fda7f2452a78d426d7ab6
7. 0xcd9bc2939f0dac121f6ccde59cca5e0b6a91414d
```

### 📈 Top Mensuales:

```
8. 0x16b29c50f2439faf627209b2ac0c7bbddaa8a881
9. 0x37e4728b3c4607fb2b3b205386bb1d1fb1a8c991
10. 0x507e52ef684ca2dd91f90a9d26d149dd3288beae
```

### ⚡ Top Semanales:

```
11. 0x96489abcb9f583d6835c8ef95ffc923d05a86825
12. 0x92672c80d36dcd08172aa1e51dface0f20b70f9a
```

Lista histórica de abril 2026. El backtest posterior excluyó 2 ballenas por P&L negativo (ver `EXCLUDED_WHALES` en `seed_whales.py`).

---

## 📊 Roadmap

### ✅ Fase 1: Monitoreo (Completada)

- [x] Identificar 12 ballenas rentables
- [x] Database SQLite con SQLAlchemy
- [x] Monitor individual con polling
- [x] Scripts de ejecución

### ❌ Fase 2: Copy Trading (Cancelada)

- [ ] Implementar detección de trades en tiempo real
- [ ] Filtros de riesgo avanzados
- [ ] Cálculo de position sizing
- [ ] Paper Trading mode
- [ ] Integración con CLOB API

### ❌ Fase 3: Producción (Cancelada)

- [ ] Testing en Paper Trading (1-2 semanas)
- [ ] Validar win rate >60%
- [ ] Deploy con capital limitado ($500-1000)
- [ ] Telegram notifications

---

## 🔧 Configuración (Fase 2 — cancelada)

No necesaria para el análisis forense. Se conserva como referencia:

```bash
cp .env.example .env
nano .env
```

Variables requeridas:

```bash
POLYMARKET_API_KEY=tu_api_key
POLYMARKET_API_SECRET=tu_api_secret
POLYMARKET_API_PASSPHRASE=tu_passphrase
PRIVATE_KEY=0xtu_private_key
DRY_RUN=true  # Siempre empezar en Paper Trading
```

---

## 📚 Documentación

- [WHALE_WATCHING_README.md](WHALE_WATCHING_README.md) - Guía completa de uso
- [Polymarket Docs](https://docs.polymarket.com) - Documentación oficial

---

## 🔐 Seguridad

- ⚠️ **NUNCA** compartas tu `PRIVATE_KEY`
- ⚠️ **NUNCA** subas `.env` a GitHub
- ⚠️ Usa `.gitignore` (ya incluido)
- 💡 Empieza siempre en Paper Trading (`DRY_RUN=true`)

---

## ⚖️ Legal & Disclaimer

**USO BAJO TU PROPIO RIESGO**

Este bot es para fines educativos y de investigación. El copy trading conlleva riesgos:

- Pérdida de capital
- Las ballenas también pierden trades
- Cambios de mercado imprevistos
- Bugs en el código

**NO** somos responsables por pérdidas financieras.

---

## 📧 Soporte

Para preguntas o issues, crea un issue en GitHub o consulta la documentación.

---

**Desarrollado con ❤️ para copiar a los mejores traders de Polymarket** 🐋
