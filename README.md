# Codex Stream Bridge

This repository now contains a small Python HTTPS server that:

1. Serves a web page on a local port.
2. Accepts a prompt from the page.
3. Starts the local `codex exec` CLI as a child process.
4. Streams the CLI output back to the browser incrementally.
5. Reuses the same Codex session across prompts unless you choose to start a new one.

## Run

```powershell
python server.py --certfile .\cert.pem --keyfile .\key.pem
```

Open `https://127.0.0.1:8000` in your browser.

## Recommended environment variables

```powershell
$env:CODEX_WEB_PORT="8000"
$env:CODEX_WORKDIR="C:\Users\mouzi\Desktop\learning_material\homepage"
$env:CODEX_SANDBOX="read-only"
$env:CODEX_WEB_TOKEN="change-me-before-public-exposure"
$env:CODEX_TLS_CERTFILE="C:\path\to\cert.pem"
$env:CODEX_TLS_KEYFILE="C:\path\to\key.pem"
python server.py
```

## Useful variables

- `CODEX_BIN`: explicit path to `codex.exe` or `codex.cmd`
- `CODEX_WEB_HOST`: bind host, default `0.0.0.0`
- `CODEX_WEB_PORT`: bind port, default `8000`
- `CODEX_WORKDIR`: working directory used for `codex exec`
- `CODEX_SANDBOX`: sandbox mode passed to Codex, default `read-only`
- `CODEX_MODEL`: optional model override
- `CODEX_WEB_TOKEN`: optional simple auth token checked through `X-Auth-Token`
- `CODEX_MAX_PROMPT_CHARS`: prompt length limit, default `12000`
- `CODEX_TLS_CERTFILE`: TLS certificate file used for HTTPS
- `CODEX_TLS_KEYFILE`: TLS private key file used for HTTPS

## End-to-end flow

1. Browser loads `/`.
2. Frontend sends `POST /api/chat` with JSON `{ "prompt": "..." }`.
3. `server.py` launches `codex exec --json`.
4. Python reads Codex stdout line by line.
5. Python converts those lines into SSE-style events.
6. Browser reads the stream and updates the page incrementally.

## Session behavior

- The first prompt starts a new Codex session.
- Later prompts reuse the current session id through `codex exec resume <session_id> -`.
- The page has a `Start a new Codex session` option for resetting context.

## Notes

- The code uses only the Python standard library.
- The homepage includes a raw event log so you can study the streamed frames.
- If you expose the port through a tunnel, use `CODEX_WEB_TOKEN`.
