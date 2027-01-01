# Nodestra

The finished code of the guide. `GUIDE.md` is the full guide, step by step, with explanations.
To learn the most, build the project yourself from the guide and use this folder to compare.

## Start it

1. Install Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Ollama](https://ollama.com/download).
2. Download the models, about 8 GB:

   ```bash
   ollama pull qwen3.5:9b
   ollama pull embeddinggemma
   ```

3. In this folder, install the packages and make a token:

   ```bash
   uv sync
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

4. Copy `.env.example` to `.env` and paste the token after `APP_TOKEN=`.
5. Check the code, then start the server:

   ```bash
   uv run python -m pytest -q
   uv run uvicorn app.server:app --host 127.0.0.1 --port 8000
   ```

6. Open http://127.0.0.1:8000 and sign in with the token.

`.env` holds your secrets and `data/` holds your chats, memories and documents. Git ignores both. Don't share them.
