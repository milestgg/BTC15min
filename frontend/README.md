# BTC Edge Engine — frontend

Vite + React 18 + TypeScript (strict) + TradingView `lightweight-charts` 4.2.3. Plain CSS, dark theme.

```bash
npm install
npm run dev      # http://localhost:5173  (proxies /api and /ws -> http://127.0.0.1:8000)
npm run build    # tsc --noEmit + vite build -> frontend/dist (served by the backend if present)
```

Preview without the backend: open `http://localhost:5173/?fixture=1` (sample data from `src/mock/sampleState.ts`, clearly labelled "FIXTURE DATA").

Layout: `src/useLiveState.ts` (WS + REST state, candle store), `src/api.ts` (fetch helpers), `src/types.ts` (mirrors `backend/core/models.py`), `src/components/*` (panels).
All URLs are relative (`api/...`, `ws` on the page host), so the production build works when served by the backend.
