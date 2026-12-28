# PU Python ZIP Upload & Run Website

This is a small WSGI website for EthioDeploy. The first page is the upload/login screen; after unlocking, upload a ZIP and press RUN.

## EthioDeploy deployment settings
1. Upload the extracted contents of this folder to the root of a GitHub repository.
2. In EthioDeploy → Settings → Build, set **Start command** to:
   `gunicorn --bind 0.0.0.0:$PORT --workers 1 --threads 4 app:application`
3. Set **Health Check Path** to `/health` (the public `/` route also returns HTTP 200).
4. Add environment variable `DASHBOARD_PASSWORD` with a strong, unique password. The dashboard username is `pu`.
5. Redeploy and wait for the health check to pass.

## How ZIP execution works
- Upload is limited to 20 MB and extracts only safe relative paths and selected text/Python file types.
- Press RUN to start one entry file: `main.py`, `app.py`, `bot.py`, `run.py`, or `start.py`; otherwise a ZIP with exactly one Python file can run.
- Other Python files remain available for imports. They are not automatically started as separate programs.
- STOP terminates the started process; output and status are shown on the page.
- Dependencies are not installed from uploaded ZIPs. Put trusted packages in the website repository's `requirements.txt` and redeploy.

## Important
Uploaded Python code runs with the website service account's permissions. This is not a secure sandbox. Do not expose this service publicly to other people or upload code you do not own and trust. Use an isolated worker/container for untrusted code. Uploaded files and running processes may be lost on redeploy or restart; configure persistent storage/worker architecture if required.
