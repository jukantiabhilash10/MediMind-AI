"""
Production WSGI entrypoint.

Local development:
    python app.py

Production:
    gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120

Gunicorn (or any other WSGI server) imports the `app` object from this file
rather than running app.py directly, so Flask's own dev-server startup code
in app.py's `if __name__ == '__main__':` block never executes in production.
"""
from app import app

if __name__ == '__main__':
    # Allows `python wsgi.py` as another way to run it locally if preferred.
    app.run()
