import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from scripts.seed_demo import seed
from src.config import SEED_DEMO
from src.database import engine
from src.domain.spec import TITLE
from src.dossier.storage import init_db as init_dossier_db
from src.http_support import database_error, request_metadata
from src.models import metadata
from src.routes import auth, batches, runs, system
from src.dossier import routes as dossier_routes


@asynccontextmanager
async def lifespan(_app):
    metadata.create_all(engine)
    init_dossier_db()
    if SEED_DEMO:
        try:
            seed()
        except Exception:
            logging.getLogger(__name__).exception("Could not install demo data")
    yield
    engine.dispose()


app = FastAPI(title=TITLE, lifespan=lifespan, docs_url=None, redoc_url=None)
app.middleware("http")(request_metadata)
app.add_exception_handler(SQLAlchemyError, database_error)
for section in (system, auth, batches, runs, dossier_routes):
    app.include_router(section.router)
