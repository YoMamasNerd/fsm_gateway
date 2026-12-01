"""API v1 Package."""

from fastapi import APIRouter

from app.api.v1.auth import router as auth_router
from app.api.v1.errors import alias_router as fehler_router
from app.api.v1.errors import router as errors_router
from app.api.v1.fahrlehrer import router as fahrlehrer_router
from app.api.v1.finanzen import router as finanzen_router
from app.api.v1.fuhrpark import router as fuhrpark_router
from app.api.v1.kalender import router as kalender_router
from app.api.v1.kassenbuch import router as kassenbuch_router
from app.api.v1.kontrolle import router as kontrolle_router
from app.api.v1.kurse import router as kurse_router
from app.api.v1.outbox import router as outbox_router
from app.api.v1.preislisten import router as preislisten_router
from app.api.v1.schueler import router as schueler_router
from app.api.v1.stammdaten import router as stammdaten_router
from app.api.v1.statistiken import router as statistiken_router
from app.api.v1.theorietermine import router as theorietermine_router
from app.api.v1.webhooks import router as webhooks_router

api_v1_router = APIRouter(prefix="/v1")
api_v1_router.include_router(auth_router)
api_v1_router.include_router(fahrlehrer_router)
api_v1_router.include_router(kalender_router)
api_v1_router.include_router(kurse_router)
api_v1_router.include_router(theorietermine_router)
api_v1_router.include_router(schueler_router)
api_v1_router.include_router(finanzen_router)
api_v1_router.include_router(fuhrpark_router)
api_v1_router.include_router(preislisten_router)
api_v1_router.include_router(stammdaten_router)
api_v1_router.include_router(statistiken_router)
api_v1_router.include_router(kassenbuch_router)
api_v1_router.include_router(kontrolle_router)
api_v1_router.include_router(webhooks_router)
api_v1_router.include_router(outbox_router)
api_v1_router.include_router(errors_router)
api_v1_router.include_router(fehler_router)

