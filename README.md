# hellofresh-menu

Publishes the dishes selected in a HelloFresh Sweden box as a static web page in Russian.

Once a day the service:

1. Logs in to hellofresh.se in headless [Camoufox](https://camoufox.com), because the login page is behind a Cloudflare challenge. Every other API call is plain HTTP with the bearer token.
2. Reads each target week's actual box (product SKU, delivery status) and its selected meals. Skipped (`PAUSED`) weeks are recorded as skipped.
3. Fetches full recipe details: ingredients per serving size, steps with photos, nutrition, allergens, add-ons.
4. Translates names, descriptions and steps to Russian through an OpenAI-compatible LLM endpoint, plus a shared glossary for ingredients and tags. Results are cached on disk, so only new dishes cost LLM calls.
5. Marks each ingredient's first use in the steps so the page can show amounts inline, e.g. "Добавьте креветки (640 г)". The amounts follow the servings switcher.
6. Writes one JSON file per week. Weeks are never deleted, and a saved box is never overwritten by an empty result or HelloFresh's default picks.

The bundled HTTP server serves `index.html` and the JSON data.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `HF_USERNAME` / `HF_PASSWORD` | — | HelloFresh account (required) |
| `HF_SUBSCRIPTION_ID` | first active | Subscription to follow |
| `WEEK_OFFSETS` | `0,1` | ISO weeks relative to today to refresh |
| `RUN_AT` | `06:00` | Daily refresh time (local `TZ`) |
| `LLM_BASE_URL` | `http://192.168.0.237:4141/v1` | OpenAI-compatible endpoint |
| `LLM_MODEL` | `gemini-3.8-flash` | Model used for translation |
| `LLM_API_KEY` | — | Optional bearer token for the LLM endpoint |
| `LLM_CONCURRENCY` | `4` | Parallel LLM requests |
| `RECIPE_CACHE_HOURS` | `72` | Recipe detail cache lifetime |
| `PORT` | `8080` | HTTP port inside the container |

Volumes: `/site` (published page and week data) and `/state` (recipe, translation and glossary caches).

## Run

```yaml
services:
  hellofresh-menu:
    image: ghcr.io/liamniou/hellofresh-menu:latest
    environment:
      HF_USERNAME: ${HF_USERNAME}
      HF_PASSWORD: ${HF_PASSWORD}
      TZ: Europe/Stockholm
    volumes:
      - ./site:/site
      - ./state:/state
    ports:
      - "8098:8080"
    shm_size: 1g
```

To refresh immediately, or to backfill past weeks:

```bash
docker exec hellofresh-menu python main.py --once
docker exec -e WEEK_OFFSETS=-2,-1 hellofresh-menu python main.py --once
```

Images are built by GitHub Actions on every push to `main` and published as `ghcr.io/liamniou/hellofresh-menu:YYYY.M.D.<run>`.
