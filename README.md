# SoundCloud-Quelle für BitChord auf Render

1. Diese Dateien in ein privates GitHub-Repo laden.
2. Render: New → Web Service → Repo wählen.
   - Language: Python 3
   - Build Command: pip install -r requirements.txt
   - Start Command: python app.py
   - Environment: ADDON_KEY = langes Zufallswort
3. BitChord → Einstellungen → Sources → Add an addon:
   https://DEIN-SERVICE.onrender.com/DEIN_ADDON_KEY
