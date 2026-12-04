"""Application entrypoint for local development and WSGI/Vercel hosting."""

import os

from app import create_app
from app.extensions import db
from app.services.seed_service import seed_demo_data
from config import IS_PRODUCTION, IS_VERCEL

app = create_app()

if __name__ == "__main__":
    if not IS_PRODUCTION and not IS_VERCEL:
        with app.app_context():
            db.create_all()
            if os.environ.get("AUTO_SEED_DEMO", "true").lower() == "true":
                seed_demo_data(create_sample_records=True)
    app.run(host="127.0.0.1", port=5000, debug=os.environ.get("FLASK_ENV") == "development")
