# Lost & Found Detective - Campus Portal

Lost & Found Detective is a lightweight Flask web application that helps campus communities report lost and found belongings, automatically match reports using AI or a built-in Python similarity engine, notify reporters of potential matches, and verify rightful ownership before revealing contact details.

## Main Features

- **User Accounts & Authentication**: Student registration, login, logout, password hashing with `Werkzeug`, and session-protected actions.
- **Lost & Found Reporting**: Dedicated reporting forms (`/submit-lost-item`, `/submit-found-item`) with optional image uploads (`PNG`, `JPG`, `JPEG`, `WEBP`) stored with `secure_filename()` and unique timestamp prefixes inside `static/item_images`.
- **AI Detective Matching Engine**:
  - Uses Google Gemini (`gemini-2.5-flash` via optional `google-genai` and `Pillow`) when `GEMINI_API_KEY` is configured to analyze item details and photos and return a 0–100% confidence score with a one-sentence explanation.
  - Falls back seamlessly to a built-in lightweight Python similarity engine (title, description, location, and optional Pillow perceptual hash/color matching) when no API key or optional packages are installed.
- **Automatic Match Alerts & Notifications**: Automatically checks new reports against open opposite-type items; matches scoring `>= 60%` generate unread notifications for both reporters without duplicating alerts for the same item pair, with a header notification bell, homepage alert banner, and **Mark as Read** action.
- **Case Details & Ownership Verification**: Login-protected `/item/<item_id>` case view showing full details, ranked AI match candidates, and a secret question verification workflow for Found items that updates status to `Claimed / Verified` and reveals the finder's name and email only upon verification.
- **Automatic Sample Data**: Seeds one Lost and one Found `"Blue Hydro Flask water bottle"` at `"Main Library"` when the `items` table is empty on startup.

## Technologies Used

- **Backend**: Python 3.11+, Flask, Werkzeug, Gunicorn
- **Database**: SQLite (`database.db`, auto-initialized on startup)
- **Optional AI / Image Analysis**: `google-genai` (`gemini-2.5-flash`), `Pillow`
- **Frontend**: Jinja2 templates with responsive custom HTML/CSS

## Local Installation & Running

1. Create and activate a virtual environment:
   ```bash
   python -m venv venv
   # Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   # macOS / Linux:
   source venv/bin/activate
   ```

2. Install the core lightweight dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. *(Optional)* Install Gemini & Pillow if you want AI vision/text matching locally:
   ```bash
   pip install google-genai Pillow
   ```

4. Run the application locally:
   ```bash
   python app.py
   ```
   The app binds to `0.0.0.0` on `PORT` (default `8080`) and is available at `http://127.0.0.1:8080`.

## Configuring `GEMINI_API_KEY`

- **Local Development**: Set `GEMINI_API_KEY` in your shell environment (never commit `.env` or API keys to GitHub):
  ```bash
  # PowerShell
  $env:GEMINI_API_KEY="your-gemini-api-key"
  # bash/zsh
  export GEMINI_API_KEY="your-gemini-api-key"
  ```
- Without `GEMINI_API_KEY` (or without `google-genai`), the application automatically uses the built-in Python similarity fallback.

## GitHub Repository Preparation

`.gitignore` excludes `venv/`, `__pycache__/`, `*.pyc`, `database.db`, `static/uploads/*`, `static/item_images/*`, and `.env` so local databases, test uploads, virtual environments, and secrets are never committed.

```bash
git init
git add .
git commit -m "Initial Lost & Found Detective campus portal"
```

## Google Cloud Run Deployment

The included `Dockerfile` uses `python:3.11-slim`, installs `requirements.txt`, exposes port `8080`, and runs Gunicorn bound to `0.0.0.0:${PORT:-8080}`.

Deploy directly from source with:

```bash
gcloud run deploy lost-and-found-detective --source . --port 8080 --allow-unauthenticated
```

### Cloud Run Security & Storage Notes

- **Secrets & API Keys**: Configure `GEMINI_API_KEY` and `SECRET_KEY` securely via Google Cloud Run environment variables (or Secret Manager) in the Cloud Run console or `--set-env-vars` / `--set-secrets`—never commit keys to GitHub.
- **Temporary Container Filesystem**: Cloud Run instances use an ephemeral in-memory/container filesystem. Local `database.db` SQLite files and images saved in `static/item_images` will reset when a container restarts or scales. For persistent production storage, migrate database persistence to Cloud SQL (or Firestore) and uploaded photographs to Google Cloud Storage.
